# Workflow dual-agent : encadrer les sessions de vibe coding

## Entrées
- Tâche : ce qu'il faut développer.
- Contexte : brief du projet, règles non négociables, code existant, conventions.
- Définition de terminé : ce qui doit être vrai pour que la tâche soit finie.
- max_iterations : 5 par défaut.

## Étape 0 : cadrage (Builder, aucun code)
Le Builder reformule la tâche en 5 lignes maximum, liste ses hypothèses et ses questions.
Si une question bloque la réalisation, le workflow s'arrête et la pose à l'humain.
Le Critic valide le cadrage avant toute ligne de code. Le Critic a accès à la tâche originale, au contexte complet et à la définition de terminé pour valider. Un cadrage faux = REJECTED immédiat.

## Étape 0.5 : plan sans code (Builder, puis validation Critic)
Après cadrage validé, le Builder produit un plan d'implémentation uniquement (étapes, fichiers impactés, risques identifiés, approche choisie) sans écrire une seule ligne de code. Le Critic valide ce plan contre la définition de terminé et le périmètre. Si le plan est insuffisant, retour au Builder pour un nouveau plan (max 2 tentatives), pas de code produit.

## Étape 1 : Builder (mistral-large-latest)
Rôle : produire la proposition la plus solide possible, pas la plus rapide.
Règles :
- Ne rien inventer : aucune API, librairie, fonction ou option dont l'existence n'est pas certaine. En cas de doute, le signaler explicitement.
- Rester dans le périmètre : aucune fonctionnalité non demandée dans le code.
- Tests obligatoires pour chaque comportement demandé, y compris les cas d'erreur.
- Gestion d'erreurs explicite sur chaque chemin critique. Aucun secret dans le code.
- Respect strict des règles non négociables du contexte.
Entrées du Builder : tâche, contexte, définition de terminé, cadrage validé, plan validé, historique COMPLET des retours du Critic (toutes les itérations précédentes, pas seulement la dernière), et le diff entre la version précédente et la version courante si itération > 1.
Sortie, en JSON strict (le parser utilisera un fallback regex si le JSON est invalide) :
- comprehension : la tâche en 5 lignes
- plan : les étapes
- code : fichiers complets ou diff
- tests : les tests et ce qu'ils prouvent
- choix : chaque décision importante et sa raison
- alternatives : options non implémentées, avec leurs avantages et inconvénients
- risques : ce qui peut casser, et pourquoi
- reponses_feedback : pour chaque problème de l'itération précédente, « corrigé » (avec l'emplacement exact) ou « contesté » (avec la justification)

## Étape 2 : vérification automatique (outils, pas un agent)
Exécuter dans un sandbox isolé : les tests (pytest), le lint (ruff), le typage (mypy), et un contrôle de sécurité de base (scan de secrets hardcodés).
Les résultats bruts sont transmis au Critic. Un échec interdit APPROVED.

## Étape 3 : Critic (modèle différent du Builder si possible, sinon température basse et consignes séparées)
Rôle : relecteur adversarial. Il part du principe que la proposition contient des erreurs et cherche à les prouver.
Il ne réécrit jamais le code. Il voit la sortie JSON du Builder, les résultats de l'étape 2, le contexte complet, et la définition de terminé.
Chaque affirmation s'appuie sur un élément vérifiable : une ligne de code, un test, une consigne.

Grille, chaque critère noté sur 10 :
1. Qualité du code (lisibilité, structure, bonnes pratiques, gestion d'erreurs)
2. Respect des consignes (couverture du besoin, exigences, périmètre)
3. Force de proposition (anticipation, alternatives documentées, scalabilité). Jugée sur les sections choix, alternatives et risques. Tout ajout de code non demandé est pénalisé dans le critère 2, jamais récompensé ici.
Repères : 0 à 3 = à refaire ; 4 à 6 = fonctionne mais fragile ou incomplet ; 7 à 8 = solide avec des défauts mineurs ; 9 à 10 = rien à redire après une relecture adversariale. Un 10 doit être justifié.

Contrôles bloquants (un seul suffit à empêcher APPROVED) :
- un test échoue, ou un comportement demandé n'est pas testé
- hors périmètre ou exigence non couverte
- règle non négociable du contexte violée
- secret exposé, faille de sécurité évidente
- API ou fonction inventée
- gestion d'erreurs absente sur un chemin critique
- régression par rapport à l'itération précédente

Pour chaque problème : gravité (bloquant, majeur, mineur), emplacement exact, correction attendue, critère qui prouvera qu'elle est faite.
À partir de la 2e itération : vérifier chaque point de reponses_feedback, trancher les contestations, signaler toute régression.
Le Critic liste toujours les 3 principaux risques restants, même mineurs.

Verdict :
- APPROVED : les 3 notes ≥ 8, moyenne ≥ 8,5, zéro bloquant, zéro majeur ouvert, tous les tests verts.
- NEEDS_IMPROVEMENT : tout le reste, si c'est corrigeable dans l'approche actuelle. Retour à l'étape 1 avec le cadrage et le plan figés.
- REJECTED : mauvaise compréhension ou violation grave. Retour à l'étape 0 (nouveau cadrage), le plan est alors remis en question.

Sortie du Critic, en JSON strict : notes, justification de chaque note, controles_bloquants, problemes, statut des retours précédents, risques_restants, verdict.

## Boucle
- 5 itérations au maximum.
- Métrique de progression = moyenne des 3 notes du Critic. Arrêt anticipé et retour à l'humain si cette moyenne ne progresse pas de plus de 0,1 point pendant 2 itérations consécutives, ou si une régression (baisse de la moyenne) revient deux fois.
- Le Builder reçoit tout l'historique des retours, pas seulement le dernier.

## Sortie du workflow
- Statut final : APPROVED (prêt pour revue humaine) ou NON APPROUVÉ (meilleure version, problèmes restants, raison de l'arrêt). Une version non approuvée n'est jamais présentée comme approuvée.
- Historique par itération : notes, verdict, problèmes, diff avec l'itération précédente, résultats des tests.
- Version finale : code, tests, choix, alternatives, risques restants.
- La fusion du code reste une décision humaine.
