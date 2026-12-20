# Recréer le site Jira de la démo

Cette fiche sert si le site Jira Cloud Free de la démo (`https://anaelyahi.atlassian.net`, projet `DEMO`) a été désactivé ou supprimé.

## Ce que contenait le site, et pourquoi rien n'est perdu

Le projet `DEMO` ne contient que des données fictives, produites par le code du dépôt. Il a été rempli le 2026-10-12 par l'injecteur (`usine donnees injecter`), à partir du Journal d'événements créé par le générateur (`usine donnees generer`, graine 42, date de génération 2026-10-12, Date d'injection 2026-10-09). Le site contenait 3 547 tickets, numérotés de `DEMO-3385` à `DEMO-6931`.

Une seule modification a été faite à la main : la transition du ticket `DEMO-1356` pendant la recette 2.7, annulée ensuite. L'état final des tickets est donc celui du Journal.

Vérifié le 2026-12-20 : le code du commit `7738600` régénère ce Journal à l'identique (42 450 événements, même vérité terrain, mêmes identifiants fictifs ; seul le numéro de version de l'en-tête diffère).

Ni la CI ni la démo en Mode repli (`demo/repli/`) ne dépendent du site Jira.

## Deux façons de recréer

1. **Avec le code actuel (recommandé).** Les titres et descriptions des tickets viennent du Corpus définitif, rédigé par LLM (Story 1.9). Ce n'est pas le texte du site d'origine, qui avait reçu le Corpus provisoire, mais c'est le Journal que produit aujourd'hui le dépôt.
2. **À l'identique du site d'origine.** Générer et injecter avec le code du commit `7738600`, dans un worktree à part (`git worktree add ../usine-7738600 7738600`). À ne choisir que si le texte exact des tickets d'origine compte.

Dans les deux cas, les numéros de tickets changent : un projet neuf numérote à partir de `DEMO-1`.

## Étapes

1. Créer un site Jira Cloud Free, avec un compte administrateur. Rien d'autre n'est à configurer dans Jira : l'injecteur crée les types de tickets, les champs, le workflow, les écrans et le projet `DEMO`.
2. Créer des jetons d'API Atlassian et renseigner `.env` : `JIRA_EMAIL`, `JIRA_TOKEN_INJECTION` (écriture, lu par l'injecteur seul) et `JIRA_TOKEN_LECTURE` (lecture, lu par `usine rapport`).
3. Dans `config/jira.yaml`, mettre l'adresse du nouveau site dans `url_site`. Mettre à jour la même adresse dans `test_jira_yaml_livre_valide` (`tests/unit/contrats/test_config.py`).
4. Si `donnees/injection/` existe encore (manifeste de l'ancien site), le mettre de côté hors du dépôt : sur un nouveau site, l'injecteur ignore cet ancien état et l'écrase.
5. Générer le Journal, le jour même de l'injection :

   ```powershell
   uv run usine donnees generer
   ```

   Sans `--date-generation`, la date de génération est celle du jour, et les Scénarios de démo sont calés sur elle.
6. Injecter :

   ```powershell
   uv run usine donnees injecter
   ```

   Compter environ 1 h 45 au débit par défaut (limites de débit de Jira). En cas d'interruption, attendre une minute puis relancer la même commande : l'injection reprend là où elle s'est arrêtée, sans doublon.
7. Reporter dans `champs` de `config/jira.yaml` les identifiants `customfield_…` écrits dans `donnees/injection/site_jira.json`. L'injecteur affiche un avertissement tant qu'ils diffèrent.
8. Vérifier : `uv run usine rapport --date-arrete <date du jour>` publie un Passage dont la source est `composite`.

## Ce qui cite encore l'ancien site

Les mesures du README (section Performance) et les comptes rendus de recette dans `_bmad-output/` citent l'ancien site et ses numéros de tickets. Ce sont des traces datées : il n'y a pas à les réécrire.
