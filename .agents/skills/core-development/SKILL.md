---
name: core-development
description: >-
  Voer een CORE-wijziging als verticale slice uit en kies gerichte Python-, dashboard- of Compose-tests voor het gewijzigde gedrag.
---

# core-development

1. Begin bij de ingang die gebruikers of workers daadwerkelijk gebruiken. Volg het pad via `core/cli.py`, `tools/windows/core.ps1`, `tools/runtime/core`, het dashboard of de worker die bij de opdracht hoort. Zoek eerst bestaande helpers, tests en fixtures rond dat pad.
2. Koppel de acceptatiecriteria aan observeerbaar gedrag. Begin met de relevante Python-module via `python -m unittest tests.<testmodule> -v` of voer de toepasselijke dashboardtest uit met `node tests/<testbestand>.cjs` wanneer de projectdocumentatie die ingang gebruikt.
3. Gebruik de Compose-definitie onder [tests/integration](../../../tests/integration) als de wijziging afhangt van echte interacties tussen services. Volg het commando en de opruimstap uit de bijbehorende projectdocumentatie voor die teststack. Controleer bij LLM-gerelateerde tests of de test mocks of een bereikbaar endpoint gebruikt.
4. Werk relevante documentatie bij volgens de [documentatiestandaard](../../../docs/standards/documentation.md). Houd ontwikkelvalidatie gescheiden van releasehandelingen.
