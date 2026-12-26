# Budget

Gestion de budget personnelle qui fonctionne entièrement sur votre ordinateur :
import des relevés Desjardins (PDF, QIF, QFX), catégorisation automatique sans
service externe, et rapports.

Document de conception : https://claude.ai/artifact/KW97ggjtHViWomwD9bnVAP

## Installer l'application (Windows)

Télécharger `Budget-<version>-installation.exe` (page Releases du dépôt, ou
« Artifacts » de la dernière exécution de « Application Windows » dans Actions)
et l'ouvrir. Pas besoin de Python, de Git ni de droits d'administrateur :
Budget s'installe pour l'utilisateur, avec un raccourci dans le menu Démarrer
(et sur le bureau si coché). L'application s'ouvre dans sa propre fenêtre ;
fermer la fenêtre quitte Budget.

L'exécutable n'est pas signé : au premier lancement, Windows SmartScreen
affiche « Windows a protégé votre ordinateur ». Cliquer « Informations
complémentaires », puis « Exécuter quand même ».

Mise à jour : lancer l'installateur de la nouvelle version par-dessus.
Les données (`%USERPROFILE%\Budget\budget.sqlite`) ne sont jamais touchées
par l'installation, la mise à jour ou la désinstallation.

Publier une version : `git tag v0.2.0 && git push origin v0.2.0` ; l'action
GitHub construit l'installateur et le joint à la version.

## Lancer depuis le code source

```
python -m venv .venv
.venv/bin/pip install -e .                 # Windows : .venv\Scripts\pip install -e .
.venv/bin/budget                            # Windows : .venv\Scripts\budget
```

Ou, sans terminal et dans une fenêtre : `pip install -e ".[app]"` puis
`budget-app` (Windows : `.venv\Scripts\budget-app.exe`, qu'on peut épingler).

L'application s'ouvre dans le navigateur à l'adresse http://127.0.0.1:8765 et
n'est accessible que depuis cet ordinateur. Les données sont dans
`~/Budget/budget.sqlite` (variable `BUDGET_DB` pour un autre emplacement).

Déjà disponible : comptes (importés ou manuels) et leurs soldes, import d'un
relevé avec aperçu (un relevé de caisse à plusieurs comptes : on choisit où va
chacun, ou on le crée ; le choix est retenu pour la fois suivante), contrôle des totaux et dédoublonnage, annulation d'un
import, liste des transactions avec recherche, virements entre vos comptes (liés
automatiquement à l'import quand une seule contrepartie convient, sinon choisis
dans l'écran de la transaction ; un lien se défait d'un clic).

## État des lecteurs

| Lecteur | Fichiers | État |
| --- | --- | --- |
| PDF Visa Desjardins | relevé mensuel de carte, ancienne et nouvelle mise en page | testé sur deux relevés réels : janvier 2026 (122 transactions) et novembre 2026 (112 transactions, deux cartes, achats en USD) ; totaux du sommaire, total de chaque carte et nouveau solde concordants |
| PDF compte Desjardins | relevé mensuel de caisse : chèques, épargne, marge de crédit, prêt | testé sur un relevé réel (6 comptes, 55 transactions, soldes concordants, 40/40 montants identiques à l'OFX) ; paiement de marge ou de prêt séparé en paiement + intérêts |
| QIF | relevés Desjardins, sorties de StatementToQif.ps1, export complet de Quicken | testé sur des exemples |
| QFX / OFX | compte chèques Desjardins, export Quicken | testé sur un exemple synthétique |

## Ligne de commande et tests

```
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m budget.cli lire releve.pdf
.venv/bin/python -m budget.cli qif releve.pdf   # remplace StatementToQif.ps1
.venv/bin/python -m pytest
```

## Confidentialité

Les vrais relevés servant aux tests vont dans `tests/fixtures/private/`, qui
n'est jamais versionné ; les tests qui en ont besoin sont sautés s'ils sont absents.
