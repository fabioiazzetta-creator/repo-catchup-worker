---
name: vibe-dual-agent
description: >-
  Encadre une session de développement avec un workflow dual-agent Builder/Critic
  (cadrage validé, plan sans code, boucle Builder -> vérifications auto -> Critic
  adversarial, max 5 itérations, verdict APPROVED/NEEDS_IMPROVEMENT/REJECTED).
  Les agents tournent sur Mistral Cloud via le workflow déployé
  `vibe-session-guard` (déploiement `fabioiazzetta-repo-catchup`). Active avec
  /vibe-dual-agent.
---

# Skill: vibe-dual-agent

Quand l'utilisateur active `/vibe-dual-agent`, rassemble ses entrées puis lance le
workflow dual-agent déployé sur Mistral Cloud. Ne lance rien sans ces trois entrées :

- **Tâche** : ce qu'il faut développer.
- **Contexte** : brief du projet, règles non négociables, code existant, conventions.
- **Définition de terminé** : ce qui doit être vrai pour que la tâche soit finie.

Optionnels : `max_iterations` (défaut 5), `builder_model` (défaut
`mistral-large-latest`), `critic_model` (défaut `mistral-medium-latest`),
`human_wait_minutes` (défaut 0 = attente humaine illimitée).

## Mode cloud (par défaut) — agents déployés sur Mistral Cloud

Le workflow `vibe-session-guard` tourne en déploiement managé hardened
`fabioiazzetta-repo-catchup` (repo `fabioiazzetta-creator/repo-catchup-worker`, branche
`main`). Pour l'exécuter depuis cet outil :

```bash
curl -X POST https://api.mistral.ai/v1/workflows/vibe-session-guard/execute \
  -H "Authorization: Bearer $MISTRAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"input": {"task": "...", "context": "...", "definition_of_done": "...",
                  "max_iterations": 5},
       "wait_for_result": true}'
```

En asynchrone : récupérer `execution_id`, puis `GET
https://api.mistral.ai/v1/workflows/executions/{execution_id}` jusqu'à `status` =
`COMPLETED` (ou `FAILED`). Si le workflow bloque sur une question, il attend une
réponse humaine (Studio → Workflows → exécution, ou update `__submit_input`) dans la
limite de `human_wait_minutes`.

Résultat attendu dans `result.result` :

- `statut_final` : `APPROVED` ou `NON APPROUVÉ` (avec `raison_arret`)
- `iterations` : historique par itération (notes /10, verdict, problèmes, contrôles
  bloquants, diff, résultats des vérifications pytest/ruff/mypy/secrets)
- `version_finale` : code, tests, choix, alternatives, risques, reponses_feedback
- `design_finale` : proposition design complète du Designer (si applicable) :
  direction retenue (démontrée supérieure sur >= 2 critères), 2-3 alternatives
  explorées avec avantages/inconvénients, structure ordonnée, tokens concrets
  (hex, tailles), comportements (états vide/erreur, responsive), accessibilité
  WCAG AA concrète, rationale, auto_critique du Designer sur sa propre
  proposition, risques
- `risques_restants`

### Intégrer dans le projet tout de suite
Si `statut_final == "APPROVED"` : écrire chaque fichier de `version_finale.code` et
`version_finale.tests` à son chemin indiqué, relatif à la racine du projet courant,
puis lancer `pytest`, `ruff check .` et `mypy .` localement pour confirmer.
Si `NON APPROUVÉ` : ne rien écrire dans le projet ; présenter la meilleure version,
les problèmes restants et la raison de l'arrêt à l'humain.

**Règle absolue** : une version `NON APPROUVÉ` n'est jamais présentée comme approuvée.
La fusion/merge du code reste une décision humaine — jamais de fusion automatique.

## Mode local (sans cloud) — protocole inline

Si l'utilisateur demande explicitement le mode local (ou pas de clé API), déroule le
protocole décrit dans `references/dual-agent-protocol.md` directement dans la session :
étape 0 cadrage (5 lignes max, hypothèses, questions bloquantes à poser à l'humain),
validation Critic, étape 0.5 plan sans code (max 2 tentatives), puis boucle
Builder -> vérifications (pytest, ruff, mypy, scan de secrets) -> Critic, avec
l'historique complet des retours transmis au Builder à chaque itération.

## Garde-fou anti-image (erreur 400 code 3051 sur Mistral Large)

Si ton outil appelle directement l'API Mistral (chat completions) et que la
conversation contient des captures (souvent des SVG rendus de slides), l'API
rejette le message : `Image content must be a URL (https://) or base64 image
(png|jpeg|gif|webp)`. L'erreur persiste tant que l'image reste dans
l'historique renvoyé à chaque appel.

Correctif : `references/anti-image-guard.py` — appeler
`clean_messages(messages)` (ou `strict=True` pour ne garder que le texte) sur
les messages à **chaque** appel API :

```python
from references.anti_image_guard import clean_messages  # adapter le chemin
messages = clean_messages(messages, strict=True)  # strict si session déjà contaminée
```

Le workflow cloud `vibe-session-guard` n'est pas concerné : il n'envoie jamais
d'images et applique une règle anti-image à chaque appel LLM.

## Fichiers

- `references/dual-agent-protocol.md` : protocole complet (prompt original).
- `references/anti-image-guard.py` : filtre anti-image pour appels API directs.
