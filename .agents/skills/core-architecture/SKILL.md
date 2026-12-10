---
name: core-architecture
description: >-
  Beoordeel CORE-gegevensstromen en wijzigingen in componentgrenzen, Redis-contracten, PostgreSQL-schema’s, views of migraties.
---

# core-architecture

- Volg de relevante keten in [CORE-ketendiagrammen](../../../docs/wiki/core-flows.md) en toets die aan [Compose](../../../docker-compose.yml), de producers, consumers en opslagcode. Breng de eigenaar van de data, schrijfgrenzen, retries en menselijke review in beeld.
- Controleer bij een schemawijziging [schema.sql](../../../schema.sql), de [migraties](../../../database/migrations) en alle betrokken lezers en schrijvers. Bepaal welke migratie-, compatibiliteits-, integriteits- en herstelcontroles voor bestaande en nieuwe installaties nodig zijn. Volg de [databasestandaard](../../../docs/standards/database.md) en gebruik de bestaande assessment- of rollbackroute waar die van toepassing is.
- Leg een gewijzigd architectuurbesluit vast als ADR en behandel een voorgesteld ontwerp volgens de RFC-route. Gebruik de [documentatiestandaard](../../../docs/standards/documentation.md) voor de documentatieplicht bij nieuwe modules, views en streams.
