<img src="https://raw.githubusercontent.com/ThomasValbret/ThomasValbret/4230ac3aebfb220a2c186a7b709fa870a9024b19/images/Sylve.webp" width="100%" alt="Un arbre dont les branches forment un graphe">

# Sylve — l’atelier des voix

[Démarrage](#démarrer-sous-linux-ou-chromeos-linux) · [Contenu](#contenu) · [Limites](#limites-actuelles)

Sylve est une interface locale de composition et d’exécution de graphes Nimgraph, avec assistant, conversation, tableaux et outils documentaires. Le présent dépôt réunit l’atelier et une copie du moteur utilisé par le projet.

## Démarrer sous Linux ou ChromeOS Linux

Python 3 et les bibliothèques système SQLite, SSL et GNU C (2.34 ou supérieure) sont nécessaires. Depuis la racine du dépôt :

```sh
sh lancer.sh
```

L’atelier est servi à `http://127.0.0.1:8765/`. Les exécutables fournis couvrent Linux x86-64 et ARM64. Gardez le terminal ouvert. Le guide complet est dans [dist/guide-local.txt](dist/guide-local.txt).

Pour autoriser les outils à lire un dossier :

```sh
sh lancer.sh --workspace /chemin/vers/le/dossier
```

Les clés ne sont pas incluses. Elles sont confiées au trousseau système quand celui-ci est disponible ou gardées en mémoire pendant la session. Les données de l’atelier restent dans le répertoire utilisateur et ne font pas partie de ce dépôt.

## Contenu

- `dist/` : interface, pont local Python, tableaux, rôles et exécutables Linux distribués.
- `dist/native/sylve_data.nim` : adaptateur Nim pour les tours de conversation et l’import CSV vers SQLite ; il est distinct du registre des outils Nimgraph.
- `nimgraph/` : copie des sources Nimgraph incluant le routage multi-fournisseur ; le code copié provient de la branche `feature/sylve-memory-sql`, commit `7bd0c6504679acc946bddb19d1c073e926f443d9`, lui-même issu du moteur routé `27798b8eb6d589df59d07e8ad5a927fa52b88b4e`. La licence du moteur figure dans `nimgraph/LICENSE`.
- `tests/` : essais locaux de l’atelier et de son pont.

Le binaire ARM du moteur distribué a été construit depuis le commit routé `27798b8` ; l’identité octet pour octet de la source avec le binaire x86-64 historique n’a pas été établie. Les deux binaires sont fournis pour faciliter le démarrage, et leur provenance ne doit pas être confondue avec une garantie de construction reproductible.

## Reconstruire le moteur et l’adaptateur

Avec Nim 2.4 ou ultérieur :

```sh
cd nimgraph
nimble build
```

Le binaire construit est `nimgraph/bin/orch`. Pour l’utiliser explicitement, depuis la racine :

```sh
sh lancer.sh --orch "$PWD/nimgraph/bin/orch"
```

L’adaptateur est indépendant et peut être compilé avec :

```sh
nim c -d:release -o:dist/native/sylve-data dist/native/sylve_data.nim
```

Sur ARM64, employer le nom de sortie `dist/native/sylve-data-arm64`. La compilation et les tests se font pour l’architecture ciblée. Le moteur, les rôles et les outils sont soumis à leurs contrats propres : consulter `nimgraph/AGENTS.md` et `nimgraph/docs/` avant de les modifier.

## Limites actuelles

Chaque message de la vue conversation démarre un nouveau parcours ; les tours achevés sont conservés localement et le contexte récent est transmis uniquement sur demande. L’import crée une base depuis un CSV ; PDF et édition SQL générale ne sont pas encore pris en charge. La mémoire locale n’est pas chiffrée. Les tests de fournisseurs ont recours à des serveurs factices et ne garantissent pas le fonctionnement d’un compte réel.

Pour tester l’atelier : `python3 -m unittest discover -s tests -p 'test*local.py'`, puis `node tests/test_conversation.cjs`, `node tests/test_designer.cjs` et `node tests/test_friendly_templates.cjs`.
