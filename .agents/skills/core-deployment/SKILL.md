---
name: core-deployment
description: >-
  Bereid een CORE-release of overdracht voor de NAS voor met de relevante migratie-, build-, health- en herstelstappen.
---

# core-deployment

- Bepaal uit de reviewbare diff welke services, schemawijzigingen en documentatie geraakt worden. Gebruik de [releasestandaard](../../../docs/standards/releases.md) voor build, start, health, heartbeats, integriteit, documentatie en changelog.
- Volg [Operations](../../../docs/wiki/operations.md) en de [Git-pullprocedure](../../../docs/project/git-wrapper-pull.md) voor het bedoelde NAS-traject. Neem bij een Finance-uitrol de relevante featuremigratie en de [Finance CLI-procedure](../../../docs/project/finance-deploy-cli.md) op in de overdracht.
- Leg per handmatige stap voor Hugo de omgeving, het commando, het verwachte resultaat en de stop- of herstelstap vast. Leid migratievolgorde af uit de featureprocedure en actuele migratiebestanden. Rapporteer welke controles al lokaal zijn uitgevoerd en welke bij de beoogde omgeving horen.
