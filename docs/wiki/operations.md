# Operations Runbook

Deze pagina is de snelle cockpit voor dagelijkse CORE- en beheercommands.

## Waar draai ik commands?

Gebruik de NAS voor runtime, cleanup en databasechecks:

```bash
cd /volume1/docker/nas-stack
core doctor
core runtime status
core cleanup assess
```

Gebruik Windows PowerShell voor commands die lokaal op Windows zijn ingericht:

```powershell
cd "\\NAS\docker\nas-stack"
.\tools\windows\core.ps1 docs build
```

`core docs build` werkt op de NAS alleen als MkDocs daar ook is geinstalleerd.

## Veelgebruikte CORE commands

```bash
core doctor
core docs build
core docs serve
core docs open
core runtime status
core runtime health
core runtime dlq
core runtime cleanlocks
core cleanup assess
core cleanup legacy-duplicates --dry-run
core cleanup legacy-duplicates --apply --confirm-delete-legacy-duplicates
core jira auth
core jira stories --project SCRUM --limit 50
```

## Docker Compose deployment

Voer deze commands op de NAS uit vanuit de repository:

```bash
cd /volume1/docker/nas-stack
```

De realtime watcher installeert zijn eigen lichte dependency bovenop het bestaande basisimage. Bouw en start alleen de watcher voor de eerste uitrol:

```bash
/usr/local/bin/docker compose build watcher
/usr/local/bin/docker compose up -d watcher
```

Controleer daarna status en logs:

```bash
/usr/local/bin/docker compose ps
/usr/local/bin/docker compose logs --tail=100 watcher
./tools/runtime/status
```

Scanner, metadata-worker, Redis en PostgreSQL hoeven voor deze eerste watcheruitrol niet opnieuw te worden gebouwd of gestart.

De eerste veilige uitrol bewaakt standaard alleen de canonieke doelroot:

```text
WATCH_ROOTS=/volume1/data
```

Dit voorkomt een langdurige eerste registratie van alle legacy- en applicatiemappen onder `/volume1`. Meerdere expliciet goedgekeurde hoofdroots kunnen later kommagescheiden worden toegevoegd. De uur- en dagscanner blijven alle geconfigureerde scanroots controleren.

Voor een normale rebuild zonder eerst containers te verwijderen:

```bash
/usr/local/bin/docker compose up -d --build scanner watcher metadata_worker
```

Voor de volledige stack:

```bash
/usr/local/bin/docker compose up -d --build
```

Stoppen en opnieuw starten zonder rebuild:

```bash
/usr/local/bin/docker compose down
/usr/local/bin/docker compose up -d
```

### Full- en intervalscans controleren

```bash
/usr/local/bin/docker compose logs --tail=100 scanner
./tools/runtime/status
```

Runtime-status toont afzonderlijk de laatste full scan, intervalscan en intervalroot. Controleer in `scan_sessions` dat beide types voorkomen:

```bash
/usr/local/bin/docker exec postgres psql -U hugo -d nasdb_test -c \
"SELECT type,status,started_at,finished_at,files_discovered,jobs_enqueued,jobs_processed
 FROM scan_sessions
 ORDER BY started_at DESC
 LIMIT 10;"
```

### SCRUM-63 — Voortgang van een gerichte hash-backfill

Een backfill wordt uitsluitend op verzoek uitgevoerd. Een installatie, het openen
van CORE Pulse en `core runtime status` starten geen backfill. De gewone full-
en intervalscans houden hun eigen registratie.

Controleer na de merge of er geen eerdere aanvraag of backfill meer loopt.
Pas na de databaseback-up eerst `database/migrations/20261229_hash_backfill_progress.sql`
toe op de CORE-database met `psql -X -v ON_ERROR_STOP=1`. Werk daarna de
metadata-worker, het dashboard en als laatste de scanner bij. Controleer hun
heartbeats. De migratie vereist de bestaande ondersteuning voor `hash_backfill`
uit `20260801_add_hash_backfill_scan_type.sql`. Bij problemen met de applicatie
kunnen de extra kolommen blijven staan. De terugmigratie in `database/migrations/rollback`
weigert zodra er nieuwe backfillhistorie is.

Bij een later, bewust gegeven verzoek via `core scanner hash-backfill --source PATH`
kiest de scanner alleen actieve ondersteunde documenten zonder SHA-256 met
positieve geregistreerde grootte. De bron is een exact pad onder de scanroot.
Tijdelijke bestanden en beschermde Finance-bronnen vallen buiten de selectie.
De worker vult alleen ontbrekende hashes aan voor ongewijzigde bestanden.
Ontbrekende of gewijzigde bestanden vragen controle van de index.

Bekijk **Recente scans** in Pulse of gebruik `core runtime status`. SQL voor
een controle zonder een opdracht in de wachtrij te plaatsen:

```sql
SELECT id, backfill_source, started_at, backfill_enqueued_at, finished_at, status,
       files_discovered, jobs_enqueued, jobs_processed, backfill_failed, backfill_error
FROM public.scan_sessions
WHERE type = 'hash_backfill'
ORDER BY started_at DESC LIMIT 10;
```

- `running` zonder `backfill_enqueued_at` betekent dat selectie of verzending loopt.
  De scanner legt het aantal bevestigde Redis-opdrachten bij afsluiting van die fase vast.
- `finished` vereist dat alle geselecteerde opdrachten succesvol zijn verwerkt.
  Een lege selectie eindigt meteen. De worker telt elk opdrachtvolgnummer één keer.
- `failed` met `selection_failed` of `enqueue_failed` betekent dat de scanner
  stopte. Reeds aangeboden opdrachten kunnen nog binnenkomen. Bij verbindingsverlies
  kan een Redis-bevestiging ontbreken. Controleer de wachtrij vóór een nieuwe aanvraag.
- Bij `worker_failed` toont `backfill_failed` het aantal fouten. Na de laatste
  uitkomst wordt de status `failed`. Koppel `scan_session_id` en `backfill_job` uit
  `scan_stream_dlq` aan `session_id` en `job_no` in `public.hash_backfill_results`.
  De eerste uitkomst blijft bewaard. Controleer bij langdurig `running` ook de
  scanner- en worker-heartbeats en onbevestigde Redis-berichten.

### SCRUM-188 — Laatste bestand van een inhoudsgroep

Bij verwijdering van het laatste actieve lid bewaart de metadata-worker de
groeps-ID en de verwijzingen vanuit beoordelingen en levenscyclusbesluiten.
De groep krijgt `selection_status = 'inactive'`, zonder `golden_file_id` of
actieve leden. De score en selectiedatum beschrijven de laatste selectie.
Het bestaande event `GOLDEN_GROUP_REMOVED` markeert het einde van die selectie.
Bij terugkeer van dezelfde SHA-256 en bestandsgrootte gebruikt de worker de
groep opnieuw. Het dashboard telt alleen groepen met een hoofdbestand.

**Handmatige uitrol na review** — Controleer de databaseback-up en de
doeldatabase van de worker. Voer vanuit de NAS-stack eerst de migratie uit
op de juiste database. Stel `DB_USER` en `DB_NAME` in de shell in op de
gecontroleerde waarden van de worker.

```bash
/usr/local/bin/docker exec -i postgres psql -X -v ON_ERROR_STOP=1 -U "${DB_USER:?}" -d "${DB_NAME:?}" < database/migrations/20261222_inactive_content_groups.sql &&
/usr/local/bin/docker compose up -d --no-deps --build metadata_worker dashboard &&
core runtime health &&
core runtime status
```

Stop bij de eerste fout. Controleer de heartbeat van de metadata-worker,
het dashboard en beide Redis-streams. Test met een proefbestand dat een
verwijdering `files.deleted_at` vult en terugkeer de groeps-ID behoudt.
De rollback in `database/migrations/rollback/` weigert zodra er inactieve
groepen zijn. Laat het schema dan staan en herstel de software vooruit.

**Bestaande DLQ** — Bewaar de bericht-ID's. Controleer eerst of de scanroots
bereikbaar zijn. Vergelijk per geraakt pad de actuele NAS-metadata met de
index en voer een gecontroleerde reconciliatie uit. Een oud DELETE-bericht
kan inmiddels naar een hersteld bestand wijzen. Speel dit nooit blind af.
Controleer na verwerking per pad de actieve of verwijderde status, de
groepsleden en de historie. Ruim alleen aantoonbaar afgehandelde berichten
op na goedkeuring. De migratie zelf verwerkt geen oude berichten.

### SCRUM-191 — Reconciliatie in CORE Pulse

Open CORE Pulse en kijk boven **Recente scans**. Het paneel vergelijkt de twee laatste
volledige scans, ook na meerdere intervalscans. De cijfers tonen de situatie tijdens
de scan. De verwerkingsteller en de wachtrijen veranderen daarna nog.

- **Ontbreekt in index** en **Afwijkende metadata** leiden tot UPSERT-opdrachten.
- **Alleen cache hersteld** telt herstelde signaturen bij correcte registraties.
  **Cache opgeschoond** telt verouderde sleutels buiten de actuele inventaris.
- **Afwezig op NAS** bevat ook paden waarvoor de drempel is bereikt.
  **Logische verwijderopdrachten** is daardoor een deel van dat aantal.
- **Niet gecontroleerd** vraagt om controle van toegangsrechten en een nieuwe scan.
- Polling en realtime tonen per metadatagroep de som van onbevestigde en nog niet
  opgehaalde berichten. Deze aantallen en de DLQ gelden voor alle scans samen.

Wacht op verwerking en lege wachtrijen. Kies bij **Controlescan nodig** via
**Instellingen** voor **Volledige scan aanvragen**. Een meting geldt alleen voor
de gescande mappen. Een eerdere scan zonder detailtellers verschijnt met streepjes.
De scanner bewaart alleen aantallen per sessie gedurende 30 dagen in Redis.

Na de merge en de gebruikelijke Git-pull op de NAS bouw je vanuit
`/volume1/docker/nas-stack` met
`/usr/local/bin/docker compose up -d --no-deps --build dashboard scanner`.
Er is geen schemamigratie nodig. Controleer de dashboard-health en scanner-heartbeat,
ververs Pulse en vergelijk de eerste volledige scan met de scan erna.

### SCRUM-190 — Automatische reconciliatie bij een volledige scan

Elke volledige scan leest de actieve PostgreSQL-registraties voor de gescande mappen.
Bij een ontbrekende registratie of een verschil in grootte, wijzigingstijd (seconden),
inode of apparaatnummer ontvangt de metadata-worker een UPSERT, ook als Redis actueel is.
Bij een juiste registratie herstelt de scanner alleen de Redis-signatuur.
Intervalscans blijven op Redis werken en tellen geen afwezigheid.

Een op de NAS ontbrekend pad met een actieve registratie in PostgreSQL telt ook zonder Redis-sleutel
mee voor de afwezigheidsdrempel (standaard twee volledige scans). De scanner en worker
controleren het pad opnieuw voor een logische verwijdering volgens SCRUM-188.
De historie blijft behouden. CORE verwijdert geen fysieke bestanden.
Losse verouderde cachevermeldingen leiden nooit zelfstandig tot een DELETE.
Finance en tijdelijke bestanden vallen buiten dit herstel. Bij een mislukte databaselezing
of afgebroken mapwandeling start geen verwijdercontrole.

Na de merge bouw je op de NAS vanuit `/volume1/docker/nas-stack` de services opnieuw
met `/usr/local/bin/docker compose up -d --no-deps --build metadata_worker scanner`.
Er is geen schemamigratie nodig. Vraag in CORE Pulse een volledige scan aan, wacht
tot de worker bij is en controleer de scantellingen, openstaande berichten en DLQ.
Herhaal de scan om de afwezigheidsdrempel te bereiken. Controleer na verwerking
met een volgende scan of dezelfde afwijkingen wegblijven. Een lege wachtrij alleen
bewijst geen volledige index. Bestaande DLQ-berichten worden niet opnieuw afgespeeld.

### SCRUM-214 — Verplaatsen naar de Synology-prullenbak

Cloud Sync kan een bestand eerst vanuit Actief naar
`@eaDir/@tmp/cloud-syncd.work.dir` verplaatsen en daarna naar `#recycle`.
De recursieve watcher koppelt die meldingen op het volledige tussenpad.
Hij publiceert uitsluitend het zichtbare pad. Terugkeer naar dezelfde naam
geeft een UPSERT, verplaatsing naar een andere zichtbare naam een MOVE.
Bij een ontbrekende tweede melding volgt na 30 seconden op de eerstvolgende
heartbeat een broncontrole met reden `cloud_sync_source_missing`.
De tijdelijke koppeling bestaat alleen in het geheugen. Bij een herstart
tijdens de verplaatsing blijft de reguliere reconciliatie het vangnet.

Bij een verplaatsing van een bewaakt bestand naar `#recycle` publiceert de
watcher een DELETE voor het oorspronkelijke pad. De metadata-worker controleert
de bereikbaarheid van de bewaakte map en of het bronpad nog ontbreekt. Alleen
een actief record krijgt een verwijderdatum en een DELETED-event met reden
`moved_to_recycle`. De historie blijft staan. Een verplaatsing uit de prullenbak
geeft een UPSERT voor het zichtbare doelpad. Bij terugzetten op hetzelfde pad
kan CORE het bestaande record herstellen. Interne prullenbakmutaties blijven
buiten de index. Reconciliatie blijft nodig bij gemiste events.

Werk eerst de metadata-worker bij en daarna de watcher. Geen schemamigratie.

```sh
/usr/local/bin/docker compose up -d --no-deps --build metadata_worker &&
/usr/local/bin/docker compose up -d --no-deps --build watcher
```

Controleer beide heartbeats. Verwijder via OneDrive uitsluitend een nieuw
proefbestand nadat CORE het heeft geregistreerd. Verifieer na de synchronisatie
één DELETED op hetzelfde file_id, behoud van eerdere gebeurtenissen, geen actief
prullenbakpad en geen nieuwe DLQ-melding. Controleer dit vóór een hercontrole
of scan. Bij problemen de vorige watcher terugzetten en daarna zo nodig de
vorige metadata-worker. Verwijder geen historie.

### SCRUM-189 — Tijdelijke bestanden

Scanner en watcher delen het bestandsfilter in `core/metadata/temporary_files.py`.
Het negeert bestandsnamen die beginnen met `~$` of eindigen op `.crswap`,
`.crdownload`, `.tmp` of `.part`, ongeacht hoofdletters. Een map zoals
`rapporten.tmp` blijft scanbaar en `rapport.tmp.pdf` blijft een normaal bestand.

Bij een hernoeming tussen een tijdelijke en een normale naam laat de watcher
de worker direct het normale pad controleren. Zo wordt ook de definitieve
versie na snel opslaan geregistreerd. De scanner verwijdert bij reconciliatie
oude tijdelijke Redis-signaturen zonder DELETE-bericht. Bestaande database-
registraties vereisen afzonderlijke controle.

Na de merge zijn beide images opnieuw te bouwen vanuit de NAS-stack.

```bash
/usr/local/bin/docker compose up -d --no-deps --build scanner watcher
core runtime health
core runtime status
```

Controleer beide heartbeats en test in een proefmap of een bestand met
achtervoegsel `.crswap` pas onder zijn definitieve naam in de index verschijnt.

### Realtime watcher controleren

```bash
core runtime health
core runtime status
/usr/local/bin/docker compose logs --tail=100 watcher
```

De status toont:

- watcher heartbeat en status;
- tijdstip van het laatste bestandsevent;
- aantal roots dat na watcherstart voor herstel is ingepland;
- huidige dirty roots die nog op gerichte reconciliation wachten.

Realtime watcher-events gebruiken `scan_stream_realtime`. De metadata-worker controleert deze prioriteitsstream vóór iedere kleine batch uit de pollingstream `scan_stream`. Daardoor blijven create, modify, move, rename en delete realtime verwerkbaar wanneer een full scan duizenden achtergrondjobs heeft ingepland.

Bij iedere watcherstart worden de toegestane hoofdroots als dirty gemarkeerd. De scanner behandelt deze roots één voor één vóór de gewone intervalrotatie. Een marker wordt alleen verwijderd wanneer de controle slaagt en er tijdens die controle geen nieuwer event voor dezelfde root is geregistreerd.

Maak voor de eerste acceptatietest uitsluitend een tijdelijke map onder `/volume1/data` en test daar create, modify, rename, move en delete. Gebruik geen productie- of legacybestanden voor deze test.

De live acceptatietest van 2026-07-26 verwerkte create en modify binnen 2 seconden, rename en move binnen 4 seconden en delete binnen 2 seconden. Zie [SCRUM-55 Realtime Scanning](../project/scrum-55-realtime-scanning.md).

### Container Manager-namen

Sluit Synology Container Manager voordat services met `docker compose up -d --force-recreate` opnieuw worden aangemaakt. Wanneer de GUI tijdens een recreatie geopend blijft, kan Container Manager een oude container-ID als prefix tonen terwijl Docker zelf nog de juiste naam gebruikt.

Controleer altijd de werkelijke namen met:

```bash
docker ps --format '{{.Names}}'
```

## NAS repository veilig bijwerken

Gebruik vanuit Windows PowerShell het wrapper-script. Het controleert op lokale NAS-wijzigingen, schakelt automatisch Git-onderhoud op de SMB-share uit en staat alleen een fast-forward toe:

```powershell
cd C:\Development\nas-stack
.\tools\windows\nas-pull.ps1
```

Via de CORE-wrapper kan hetzelfde met:

```powershell
.\tools\windows\core.ps1 git pull
```

Gebruik geen gewone `git pull` vanuit `\\NAS\docker\nas-stack`; packfile-renames en automatisch repository-onderhoud zijn via SMB niet betrouwbaar. De wrapper zet `maintenance.auto=false` voor zowel fetch als merge, omdat beide commands anders na hun hoofdactie alsnog een repack kunnen starten.

## Documentation workflow

Gebruik voor documentatie twee strikt gescheiden modi:

| Doel | Uitvoeren op | Commando | URL |
|---|---|---|---|
| Lokale ontwikkelpreview | Windows-laptop | `python -m core.cli docs serve` | `http://127.0.0.1:8000/wiki/` |
| Permanente gereviewde Wiki | NAS via SSH | `core docs serve` | `http://192.168.68.105:8000/wiki/` |

Ontwikkel documentatie lokaal in `C:\development\nas-stack\docs`:

```powershell
cd C:\development\nas-stack
python -m core.cli docs serve
```

Dit foreground-proces moet tijdens de lokale preview openblijven. Stop het met
`Ctrl+C`.

De permanente NAS-Wiki start of controleer je vanuit SSH zonder
foreground-proces:

```bash
cd /volume1/docker/nas-stack
core docs serve
```

Het commando start `nas-docs-1` op de achtergrond. Open daarna:

```text
http://192.168.68.105:8000/wiki/
```

Alleen voor een tijdelijke MkDocs-ontwikkelserver op NAS-loopback:

```bash
core docs dev
```

`core docs dev` blokkeert de terminal en is vanaf een laptop alleen via een
SSH-tunnel bereikbaar. Gebruik dit niet voor de permanente Wiki.

Voer `python -m core.cli docs serve` niet op de NAS uit. Dat start daar nog een
losse loopbackserver op `127.0.0.1:8000` en kan leiden tot
`OSError: [Errno 98] Address already in use`. Gebruik op de NAS altijd
`core docs serve` of `core docs deploy`.

Na review en merge naar `main` voer je vanuit SSH op de NAS uit:

```bash
cd /volume1/docker/nas-stack
core git pull
```

CORE gebruikt hiervoor een tijdelijke Git-container; Git hoeft niet als
Synology-pakket geïnstalleerd te zijn. Als `docs/`, `mkdocs.yml`, de docs-
Dockerfile of nginx-configuratie is gewijzigd, toont de pull de gewijzigde
bestanden en vraagt `Permanente Wiki opnieuw bouwen? [j/N]`. Enter of `N` slaat
de langdurige rebuild over.

Voor expliciet, niet-interactief gedrag zijn twee opties beschikbaar:

```bash
core git pull --rebuild-docs  # bouwen als documentatiewijzigingen zijn gevonden
core git pull --skip-docs     # tijdens deze pull nooit bouwen
```

Een niet-interactieve pull zonder optie blokkeert niet en slaat de Wiki-rebuild
over. De repository wordt wel op dezelfde veilige manier fast-forward bijgewerkt.
Bij andere wijzigingen blijft de docs-container ongemoeid.

Controleer na een expliciet gekozen publicatie de containerstatus met
`docker compose ps docs` en open `/wiki/` in de browser.

De Material for MkDocs 2.0-waarschuwing is upstream en geen build failure
zolang MkDocs eindigt met `Documentation built`.

## Cleanup workflow

### Database schema review

Run the read-only SCRUM-53 assessment before proposing column removal:

```bash
cd /volume1/docker/nas-stack
/usr/local/bin/docker exec -i postgres psql -U hugo -d nasdb_test \
  < database/assessment/schema_review.sql
```

The assessment contains only `SELECT` statements. The current evidence and candidate classifications are documented in `project/reports/SCRUM-53-database-schema-review.md`.

Maak eerst een databasebackup. Zie [PostgreSQL](postgres.md).

Run daarna de read-only assessment:

```bash
core cleanup assess
```

Run de legacy duplicate dry-run:

```bash
core cleanup legacy-duplicates --dry-run
```

Controleer de exports:

```bash
ls -lh project/exports/controlled-cleanup/
cat project/exports/controlled-cleanup/latest.md
```

Controleer vooral:

- `latest-summary.csv`
- `latest-candidates.csv`
- `latest-blocked.csv`
- `latest-cascade-impact.csv`
- `latest-size-mismatches.csv`

Apply mag pas na backup en controle:

```bash
core cleanup legacy-duplicates --apply --confirm-delete-legacy-duplicates
```

Verifieer daarna opnieuw:

```bash
core cleanup legacy-duplicates --dry-run
core cleanup assess
```

## Database backup

Vanaf de NAS:

```bash
cd /volume1/docker/nas-stack
mkdir -p project/exports/db-backups
docker exec postgres pg_dump -U hugo -d nasdb_test -Fc > project/exports/db-backups/nasdb_test-before-cleanup-$(date +%Y%m%d-%H%M%S).dump
ls -lh project/exports/db-backups | tail -5
```

Vanuit Windows PowerShell via SSH:

```powershell
ssh hugo@NAS "cd /volume1/docker/nas-stack && mkdir -p project/exports/db-backups && /usr/local/bin/docker exec postgres pg_dump -U hugo -d nasdb_test -Fc > project/exports/db-backups/nasdb_test-before-cleanup-$(date +%Y%m%d-%H%M%S).dump && ls -lh project/exports/db-backups | tail -5"
```

## Niet in Git

Deze lokale bestanden en mappen horen niet in Git:

```text
core/cache/
core/secrets/credentials.yaml
project/exports/db-backups/
project/exports/controlled-cleanup/
project/exports/legacy-assessment/
site/
```

## Permanente CORE-documentatie

De documentatie wordt tijdens de image-build statisch gegenereerd en door een
read-only nginx-container aangeboden. Er draait geen MkDocs-ontwikkelserver in
productie.

Build en start alleen de documentatieservice:

```bash
cd /volume1/docker/nas-stack
docker compose build docs
docker compose up -d docs
docker compose ps docs
```

Open thuis of via OpenVPN:

```text
http://192.168.68.105:8000/wiki/
```

De root-URL `http://192.168.68.105:8000/` verwijst automatisch door naar
`/wiki/`. De hostpoort bindt alleen aan het LAN-adres van de NAS. Er hoort geen
port-forward voor poort 8000 op het KPN-modem te bestaan. De DSM-firewall staat
alleen het lokale netwerk `192.168.68.0/24` en het VPN-netwerk `10.8.0.0/24`
toe.

Na review, merge en `core git pull` publiceer je de goedgekeurde versie:

```bash
cd /volume1/docker/nas-stack
core docs deploy
```

Hierdoor worden lokale conceptwijzigingen nooit automatisch gepubliceerd.
Alleen de gereviewde Git-versie uit de NAS-checkout wordt in `nas-docs-1`
opgenomen.

## CORE Pulse dashboard

CORE Pulse is het visuele, read-only operationele dashboard van CORE. Het toont
live scanner- en workerheartbeats, recente scans, wachtrijen, kerncijfers,
classificatievoortgang en NAS-capaciteit.

Publiceer na review en merge vanaf de NAS:

```bash
cd /volume1/docker/nas-stack
core git pull
core dashboard deploy
core dashboard status
```

Open thuis of via OpenVPN:

```text
http://192.168.68.105:8080/coredashboard
```

De root van poort 8080 verwijst door naar `/coredashboard`. De service bindt
alleen aan het LAN-adres van de NAS. Er hoort geen port-forward voor poort 8080
op het modem te bestaan; de DSM-firewall staat alleen LAN en OpenVPN toe.

Het MVP bevat geen muterende API-routes en krijgt geen Docker-socket. Een latere
interactieve versie gebruikt een afzonderlijke commandlaag met een vaste
allowlist, autorisatie, invoervalidatie, dry-run/confirmatie, asynchrone
taakstatus en auditlogging. Daarmee kunnen later onder andere file reviews en
gerichte scans veilig worden toegevoegd zonder de read-only querylaag te
vervangen.
