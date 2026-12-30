# SCRUM-116 — gecontroleerde uitvoerwachtrij

CORE brengt cleanup en persoonlijke migratie samen in één menselijke
goedkeuringsflow. Kandidaten blijven inhoudelijk verschillende actietypen; alleen
de selectie, batchstatus en voortgang gebruiken hetzelfde contract.

## Zelfstandig hernoemen (SCRUM-212)

Kies in Werkset **Oordeel → Open naamvoorstellen**. Kies alle statussen om ook
inactieve documenten te zien. Op de documentkaart staat **Bestandsnaam wijzigen**.

- **Als voorstel bewaren** slaat alleen een naam op. Ook het beoordelen van
  categorie, familie of doelpad start geen hernoeming.
- **Nu hernoemen** toont de uiteindelijke naam met behoud van extensie. Pas na
  bevestiging verwerkt de uitvoeringsworker het verzoek in de huidige map.
  Gewone batches en capaciteitsgrenzen hebben voorrang. De status staat op de
  kaart en in **Naamhistorie**. Vernieuw de kaart na uitvoering.
- Alleen onder Persoonlijk/Actief en Persoonlijk/Inactief. Een open archiefnominatie
  blijft bestaan. Een lopende batch, verwijderreview, ander bronbestand, afwijkende
  hash, symlink of bezette naam blokkeert uitvoering. Ook een eerder verwijderd
  bestand kan het doelpad nog reserveren in PostgreSQL.
- De worker controleert SHA-256 lokaal. De dashboardcontainer krijgt geen
  schrijfrechten op bestanden. Het oorspronkelijke oordeel blijft in de historie.
  Na een onderbreking herkent de worker hetzelfde bestand op het nieuwe pad aan
  apparaatnummer, inode en hash. Controleer bij twijfel eerst de naamhistorie.

### Handmatige uitrol

Controleer de databaseback-up en rond lopende batches af. Voer op de NAS vanuit
de stackmap na de merge en pull eerst de migratie uit (met de bestaande lokale
PostgreSQL-instellingen). Werk daarna beide services bij.

```sh
/usr/local/bin/docker exec -i postgres psql -X -U "${DB_USER:?}" -d "${DB_NAME:?}" -v ON_ERROR_STOP=1 < database/migrations/20261230_workset_filename_requests.sql
/usr/local/bin/docker compose up -d --no-deps --build controlled_execution_worker dashboard
/usr/local/bin/docker compose ps controlled_execution_worker dashboard
```

Stop bij een fout. De migratie neemt actuele afwijkende namen als bewaard voorstel
over en maakt geen uitvoeringsopdrachten. Controleer de dashboard-health, de
worker-heartbeat en de status in public.v_workset_filename_requests. Gebruik voor
de eerste Linux-controle een apart proefbestand. Controleer dezelfde file_id,
map, extensie en hash, een RENAMED-event en de bestaande beoordelingen.
Bij terugval eerst de worker stoppen, open opdrachten controleren en de vorige
applicatieversie terugzetten. Laat de tabellen en de locatieview intact voor de
historie. Een naam terugzetten is een nieuwe, expliciete hernoeming.

### Lokale integratietest

Gebruik een lege, tijdelijke PostgreSQL-database scrum212_test op 127.0.0.1:55312
met gebruiker coretest, PGPASSWORD en PYTHONPATH naar de repository. Voer
`python tests/integration/workset-rename/run.py` uit met psycopg2 en xxhash.
Het script gebruikt uitsluitend tijdelijke proefbestanden en draait alle SQL terug.

## Prioriteit

1. exacte duplicaten naar quarantaine;
2. menselijk beoordeelde inhoudelijk vergelijkbare PDF's naar quarantaine;
3. verwijderreviews naar quarantaine;
4. reguliere migratie naar Actief;
5. reguliere migratie naar Inactief.

Een file-ID komt maximaal één keer in een batch. De actie met de laagste
risicoprioriteit wint. Een batch bevat maximaal 25 bestanden.

## Controlegrens

De read-only inventaris vult uitsluitend een voorstel. Na selectie ontstaat een
immutable batch met een evidence-snapshot. Goedkeuring en alle workerstatussen
zijn append-only events. Bestanden worden nooit permanent verwijderd.

```mermaid
flowchart LR
  A[Candidate views] --> B[Read-only queue]
  B --> C[Maximaal 25 selecteren]
  C --> D[Menselijk akkoord]
  D --> E[Immutable batch]
  E --> F[Achtergrondworker]
  F --> G[Hash en doel opnieuw controleren]
  G --> H[Verplaatsen en verifiëren]
  H --> I[Watcher-event correleren]
  I --> J[Resultaat en rollback]
```

## Eerste slice

De eerste slice levert het databaseschema, deterministische prioritering en een
read-only CLI-inventaris:

```bash
core workset execution-queue --limit 25 --dry-run
```

Deze opdracht schrijft niets en verplaatst geen bestanden. Vervolg-slices voegen
dashboardselectie, expliciete accordering, één resource-aware worker,
voortgangsweergave, notificatie, reconcile en rollback toe.
