---
name: core-jira
description: >-
  Gebruik de CORE Jira-integratie en houd een Jira-item, Git-branch en GitHub-PR traceerbaar tijdens CORE-ontwikkelwerk.
---

# core-jira

- Neem de sleutel en acceptatiecriteria van het relevante bestaande Jira-item over. Gebruik dezelfde sleutel in branch, commit of PR volgens het patroon van de omliggende wijzigingen. Houd in de PR het verband tussen acceptatiecriteria, diff en testresultaat zichtbaar.
- Gebruik [Operations](../../../docs/wiki/operations.md) en [core/cli.py](../../../core/cli.py) voor de beschikbare commando’s. `core jira auth` controleert de verbinding. `core jira epics --project SCRUM --dry-run` en `core jira stories --project SCRUM --dry-run` tonen de beoogde query. Zonder dry-run halen epics en stories gegevens op en kunnen ze lokaal cachen. Controleer de huidige `sync`-implementatie bij gebruik. Deze toont een plan.
- Gebruik de [CSV-importnotities](../../../project/exports/jira_import_notes.md) voor werk aan de versieerbare projectexport. Behandel het uitvoeren van een import en het schrijven naar Jira als afzonderlijke handelingen.
