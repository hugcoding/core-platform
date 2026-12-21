# Project Documentation

[CORE-herstelhandleiding voor Windows](core-herstelhandleiding.md)

[CORE-back-up en noodherstel](core-backup-noodherstel.md)

Deze sectie ontsluit de projectdocumentatie binnen de MkDocs-site.

## Bronnen

De repository bevat de volgende projectartefacten:

| Locatie | Inhoud |
|---|---|
| `project/PROJECT_STATUS.md` | Gegenereerde projectstatus en inventarisatie |
| `project/issues/` | Lokale issuebeschrijvingen |
| `project/epics/` | Epicdocumentatie |
| `project/releases/` | Releasebeschrijvingen |
| `project/sprints/` | Sprintdocumentatie |
| `project/reports/` | Onderzoeks- en beslisrapporten |
| `project/exports/` | Jira- en operationele exports |

Jira is de actuele bron voor planning en issue-status. De repository bewaart technische rapporten, migratieplannen en gegenereerde snapshots die samen met code moeten worden gereviewd.

## Actuele database-evolutie

De eerste read-only fase van SCRUM-53 inventariseert het PostgreSQL-schema en classificeert mogelijke opruimkandidaten. Bekijk [SCRUM-53 Database Review](scrum-53-database-schema-review.md) voor de bevindingen en het gecontroleerde vervolgplan.

De actuele lokale LLM-classificatiepilot, ACC-opslag, menselijke reviewgrens en
de afspraak over Engelse technische codes met Nederlandse labels en fysieke
doelpaden staan in [SCRUM-85 Persoonlijke LLM-classificatie](scrum-85-personal-llm-classification.md).

De read-only selectie van DOCX- en XLSX-golden records voor een dynamische
werkset staat in [SCRUM-89 Actieve werkset pilot](scrum-89-active-workset-pilot.md).

De minimale, immutable en OAP-gescheiden opslag van business policies staat in
[SCRUM-92 Database-backed CORE policies](scrum-92-policy-registry.md). De eerste
policy bevat het negenmaandenvenster voor actieve PDF-, Word- en Exceldocumenten.
De veilige retentieslice staat in
[SCRUM-104 lifecycle-nominaties](scrum-104-lifecycle-nominations.md):
archief- en verwijdernominaties blijven onafhankelijk van de actieve werkset en
wijzigen geen bestanden.
De eerste herstelbare uitvoeringsstap staat in
[SCRUM-104 duplicate-cleanup-pilot](scrum-104-duplicate-cleanup-pilot.md): alleen
gevalideerde overtollige exacte kopieën binnen `/volume1/data` kunnen na een
dry-run en expliciete goedkeuring naar CORE-quarantaine worden verplaatst.

De read-only databasegroeimeting en contractgrenzen voor operationele, semantic-
en classificatiedata staan in
[SCRUM-78 Databasegroei en contractgrenzen](scrum-78-database-growth-review.md).

De actuele OneDrive-werkset wordt los van de historische NAS-data beoordeeld.
Bekijk [SCRUM-76 OneDrive-baseline en golden-recordreview](scrum-76-onedrive-baseline.md)
voor bronautoriteit, exacte matching, ruimtebesparingsbovengrenzen en de veilige
reviewflow. De [proef met Microsoft Graph Delta en Cloud Sync](onedrive-graph-delta.md)
beschrijft de aparte bidirectionele test en de voorgestelde bronherkenning.

Statische documentdatums worden generiek en append-only opgeslagen, los van
`metadata.created_at`. Bekijk [SCRUM-69 Datum-evidence en provenance](scrum-69-date-evidence.md)
voor het uniforme Office/PDF-contract, de temporal-profileview en de backfillprocedure.

Individuele lokale AI-aanvragen lopen asynchroon en resource-aware. Bekijk
[SCRUM-106 Asynchrone AI-wachtrij](scrum-106-async-ai-queue.md) voor prioriteit,
CPU/RAM-begrenzing, de alarmbel en expliciete menselijke overname.

Alleen openen of sluiten wordt niet langer als documentwijziging behandeld. Zie
[SCRUM-114 openen is geen wijziging](scrum-114-watcher-read-events.md) voor de
materiële toestandscontrole en append-only correcties van historische schijnevents.

## Projectworkflow

Ontwikkel en commit vanuit de lokale workspace:

```powershell
cd C:\Development\nas-stack
git status
git add <bestanden>
git commit -m "Beschrijving"
git push origin main
```

Werk daarna de deployment-checkout veilig bij:

```powershell
.\tools\windows\core.ps1 git pull
```

Zie [Operations](../wiki/operations.md) voor Docker Compose-deployment, databasebackup en runtimecontrole.
