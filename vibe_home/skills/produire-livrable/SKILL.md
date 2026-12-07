---
name: produire-livrable
description: Rédige un livrable (note, note de décision, mail, support) pour une audience donnée, à partir de l'état du projet. Utilise ce skill quand le chef de projet demande une note, un mail, une synthèse ou un support.
user-invocable: true
---

# Produire un livrable

1. **Cadrer.** Détermine l'audience (`perso`, `projet`, `direction` ou `public`), le destinataire, l'objectif (informer, faire décider, demander) et la longueur. Si l'audience n'est pas claire, demande-la avant d'écrire.
2. **Rassembler.** Ne prends dans `etat/` que les éléments dont l'audience est compatible : un livrable `direction` peut citer `projet` et `direction`, jamais `perso`. Un livrable `public` ne cite que des éléments `public`, et rien qui concerne un autre fournisseur que le destinataire.
3. **Rédiger le fichier maître** en Markdown dans le dossier de l'audience : `2_Projet/Livrables/`, `3_Direction/` ou `4_Public/`, nommé `<Type>_<Objet>_AAAA-MM-JJ.md`. Pour une note de décision : contexte, options, recommandation, décision attendue, échéance. Chaque chiffre ou affirmation renvoie à un fait `F-xxx` ou à une origine.
4. **Si un fichier du même nom existe**, ne l'écrase pas : lis-le, signale les différences avec ce que tu allais écrire et demande comment procéder.
5. **Rendre le livrable Office** si un fichier .docx/.xlsx/.pptx est demandé — approche hybride : tu ne produis que le contenu (le fichier maître `.md`, ou un `.csv` pour un tableur) ; c'est `outils/produire_livrable.py` qui fait le rendu OOXML via le binaire officecli :
   `./py.bat outils/produire_livrable.py "<fichier maître.md>" "<Type>_<Objet>_AAAA-MM-JJ.docx>" <audience>`
   - `.docx` depuis un `.md` (titres ATX, listes, tableaux GFM, gras) ; `.xlsx` depuis un `.csv` (ou la 1re table d'un `.md`) ; `.pptx` depuis un `.md` (séparer les slides par une ligne `---`) ou depuis un `.json` (deck à la charte de l'entreprise, voir ci-dessous).
   - Le script retrouve seul le binaire (`<assistant-cdp>/bin/officecli.exe`, ou variable d'env `OFFICECLI`), produit le fichier à côté du maître, le copie dans le dossier de l'audience (`1_Perso`, `2_Projet/Livrables`, `3_Direction`, `4_Public`) et conserve la source `.md`/`.csv`.
   - Relis le rendu pour vérifier : `officecli view "<fichier>" text` (docx/xlsx) ou `outline` (pptx).
   - **Modèle de mise en forme (docx/xlsx)** : si un modèle existe dans `modeles/`, passe-le avec `--template` — le contenu ajouté hérite de ses styles (espacements, polices, marges ; pour un xlsx, la feuille « Suivi » est remplie si elle existe) :
     `./py.bat outils/produire_livrable.py "<md>" "<sortie.docx>" <audience> --template modeles/<modele>`
   - **PowerPoint à la charte (.pptx)** : ne rédige pas un .md de slides. Lis d'abord `modeles/template_deck.contract.json` : il liste les **types de slides** (`cover`, `agenda`, `section`, `content`, `chart`, `table`, `photo`, `highlight`, `closing`), leurs champs exacts et leurs **limites de longueur** (`max`, `max_chars`…). Rédige un **`content.json`** à côté du fichier maître : `{"deck_title": "...", "footer": "JJ/MM/AAAA - <objet>", "slides": [{"type": "cover", "title": "...", "subtitle": "..."}, {"type": "agenda"}, {"type": "section", "title": "..."}, {"type": "content", "title": "...", "body": [...]}, ...]}`. Règles : le champ `type` choisit la mise en page, les autres clés sont les champs du type (aucune autre clé) ; `body` = liste d'items, une chaîne = puce, ou `{"text": "...", "style": "chapeau|texte|titre|puce|tiret"}` (commence par un `chapeau` d'une phrase) ; `table` = liste de lignes, la 1re = en-têtes ; `chart` = `{"type": "column|bar|line|pie", "categories": [...], "series": [{"name": "...", "values": [...]}]}` ; `agenda` sans `chapters` construit seul le sommaire depuis les slides `section` ; numéros de chapitre, pied de page et numéros de slide sont automatiques. Une idée par slide : si un contenu dépasse une limite, scinde-le sur deux slides plutôt que de le tasser. Puis :
     `./py.bat outils/produire_livrable.py "<content.json>" "<Type>_<Objet>_AAAA-MM-JJ.pptx>" <audience>`
     Le script délègue à `outils/generer_deck.py`, qui crée chaque slide depuis les layouts de la charte (`modeles/template_deck.pptx`) et **valide strictement** le content.json : en cas d'erreur, la sortie liste chaque problème avec son chemin (ex. `slides[3].body trop long`, `champ inconnu 'bullets'`) — corrige le content.json et relance jusqu'à `"success": true`. Ne modifie jamais le .pptx à la main ni avec officecli : régénère-le depuis le content.json, qui est le fichier maître du support.
6. **Relire** le livrable contre `memoire/preferences.md` (style, formes attendues).

Réponse finale : chemin du fichier, audience, et liste des éléments `perso` volontairement exclus, s'il y en a.
