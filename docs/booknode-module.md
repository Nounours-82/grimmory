# Module Booknode

Le service compagnon Python réutilise le script `update-booknode-series.py`. Il conserve les correspondances et les états de recherche dans SQLite. La page **Outils → Booknode** utilise la session Grimmory et les droits de modification des métadonnées du compte connecté.

## Installation sur le même serveur que Grimmory

Utilisez Python 3.9 ou plus récent. Placez `scripts/booknode-module.py` et `scripts/update-booknode-series.py` dans le même dossier. Le service utilise uniquement la bibliothèque standard de Python.

Configurez la même variable `BOOKNODE_MODULE_SECRET` dans l’environnement de Grimmory et du service compagnon. Générez une clé aléatoire avec cette commande.

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Démarrez ensuite le module avec un compte qui peut écrire dans le dossier de sa base SQLite.

```bash
python3 scripts/booknode-module.py --database /var/lib/grimmory-booknode/catalogue.sqlite
```

Le module écoute sur `127.0.0.1:6061` et contacte Grimmory sur `http://127.0.0.1:6060`. Si nécessaire, utilisez `--port` sur le module et la même valeur dans `BOOKNODE_MODULE_PORT` côté Grimmory. Utilisez `--grimmory` si l’instance écoute sur un autre port local. Un gestionnaire de services peut exécuter le module en arrière-plan avec ces paramètres.

## Utilisation

1. **Rechercher les livres à traiter** parcourt les livres sans résultat mémorisé. Les liens trouvés, les absences de résultat et les recherches ambiguës sont enregistrés. En cas d’interruption, les livres restants seront repris à la prochaine exécution.
2. **Modifier les liens** permet de saisir une fiche de livre, une fiche de série ou les deux. **Rechercher à nouveau la sélection** relance la découverte pour les livres cochés.
3. Lancez **Aperçu des séries** ou **Aperçu des fiches de livres**. Choisissez de remplir les champs vides ou de proposer des remplacements. Mémorisez ce mode si vous souhaitez le retrouver lors de la prochaine session.
4. Cochez les changements à retenir et cliquez sur **Appliquer les modifications sélectionnées**. Les champs verrouillés sont ignorés. Si une valeur change dans Grimmory pendant l’aperçu, relancez l’aperçu avant de l’appliquer.

Booknode peut bloquer les requêtes automatiques. Dans ce cas, les livres restants conservent leur état et les liens déjà enregistrés restent disponibles. La consultation des fiches liées dépend aussi de la disponibilité de Booknode. Les aperçus et les tâches en cours sont conservés en mémoire pendant l’exécution du service.
