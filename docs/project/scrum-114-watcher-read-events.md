# SCRUM-114 — openen is geen wijziging

Synology kan een filesystemmelding geven wanneer een document alleen wordt geopend en
gesloten. De watcher stuurde die melding als `UPSERT` door. De Metadata Worker maakte
daar voor ieder bestaand pad automatisch een `MODIFIED`-event van, ook wanneer grootte,
mtime en filesystem-identiteit exact gelijk waren gebleven.

CORE vergelijkt daarom voortaan eerst bestandsgrootte, filesystem-mtime,
filesystem/device-identiteit en inode. Zijn deze signalen allemaal gelijk en is geen
geforceerde metadataherbouw gevraagd, dan wordt de melding als niet-materieel genegeerd.
Echte writes, moves, renames en deletes blijven via de bestaande verwerking lopen.

## Historische correcties

### SCRUM-218 — beoordeling zonder ongeldigverklaring

De batch `SCRUM-218/v1` koppelt 12.745 beoordelingen aan bestaande event-ID's.
De tabel `file_event_assessments` accepteert alleen aanvullingen. Een herbeoordeling
krijgt een nieuwe batchsleutel. De hoogste assessment_id per event is actueel.
De beoordeling is onafhankelijk van `file_event_corrections` en verandert
de geldigheid van een event niet. Gebruik in DBeaver bijvoorbeeld

```sql
SELECT classification, assessment_reason, count(*) AS aantal,
       count(*) FILTER (WHERE is_effective) AS effectief
FROM public.v_assessed_file_events
WHERE batch_key = 'SCRUM-218/v1'
GROUP BY 1, 2 ORDER BY 1, 2;
```

In Pulse en de correctie-CLI valt een beoordeeld event buiten de open selectie.
Onzeker blijft zichtbaar bij de beoordelingen. De bestaande brondata,
bestandstijden en menselijke lifecyclebesluiten blijven behouden. Alleen een
effectieve, bewezen inhoudswijziging kan via v_confirmed_file_activity een
extra signaal leveren. De datum is het moment van waarneming door CORE.
Het is geen bewijs van openen door een gebruiker of het precieze bewerkingstijdstip.

De gecontroleerde import is eenmalig. Gebruik bij reconstructie op dezelfde
uitgangsdatabase `python tools/runtime/prepare_event_assessments.py <register.sqlite>`
en stuur de uitvoer rechtstreeks naar psql met ON_ERROR_STOP. Standaard volgt
een rollback inclusief herhalingstest. Alleen met `--commit` wordt opgeslagen.
De invoer blijft lokaal buiten Git. Verschillen met de oorspronkelijke
kandidaten of redenen breken de transactie af. Voer de historische import
niet opnieuw uit bij reguliere releases.

Na de migratie dashboard en metadata_worker vernieuwen. Controleer in Pulse
de tellingen en in de CLI de dry-run. Bij terugdraaien van de applicatie
blijven beoordelingen bewaard. Herstel zo nodig uitsluitend de eerdere
v_active_document_workset via 20260810_add_active_document_workset_view.sql.

### Correctieregels

Oorspronkelijke events worden niet verwijderd. De migratie voegt append-only
`file_event_corrections` toe. SCRUM-216 scheidt onderzoekssignalen van correctiebewijs.
Pulse toont per bron meldingen van hash-backfill en historische watcher- of scanner-
meldingen die meer dan vijf minuten na de huidige bestandstijd op hetzelfde pad liggen.
Die tijd kan achteraf zijn veranderd. Geen van deze signalen volstaat voor correctie.
Alleen een actief MODIFIED-event met vastgelegde gelijke volledige SHA-256 en gelijke
grootte komt in aanmerking. Eerdere correcties blijven ongewijzigd.

De worker behandelt aanvulling van een ontbrekend apparaatnummer bij gelijke grootte,
mtime en inode zonder tegenstrijdige hash als indexonderhoud. Bij een bestaande
SHA-256 wordt deze opnieuw berekend zodra de stat-controle een verschil ziet.
INDEX_METADATA_FILLED bewaart de laatste mutatie en de activiteitstijd. Een gewone
controle zonder verschil blijft stil. Een filesystemmelding bewijst geen menselijk openen.

### Categorieën in Pulse en DBeaver

Voer na de merge op de NAS vanuit `/volume1/docker/nas-stack` de viewmigratie uit.
Stop bij fouten. Bouw daarna dashboard en metadata_worker opnieuw.

```sh
/usr/local/bin/docker exec -i postgres psql -X -v ON_ERROR_STOP=1 -1 -U hugo -d nasdb_test < database/migrations/20261231_event_categories.sql
```

De view behoudt elk origineel event, inclusief eerder gecorrigeerde en ongeldig
verklaarde meldingen. Filter op `is_effective` voor de operationele historie.
De categorie beschrijft de gebeurtenis. De bron laat zien hoe CORE die waarnam.
MODIFIED uit hash_backfill of index_reconciliation valt onder indexbeheer.
Een gewone scannerwaarneming van MODIFIED blijft documentactiviteit met
zichtbare technische bron. Een menselijke handeling is daarmee niet bewezen.
OPEN wordt alleen ingedeeld als zo'n event daadwerkelijk bestaat.

```sql
SELECT event_category, event_type, source, count(*) AS totaal,
       count(*) FILTER (WHERE is_effective) AS effectief
FROM public.v_file_events_categorized
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;
```

Vergelijk de sommen met file_events en v_file_events_effective. Bij terugdraaien
verwijdert de gelijknamige rollback alleen de nieuwe view.

Controleer in Pulse onder Bestandsgebeurtenissen de totalen en de laatste twintig
correcties. De meting vernieuwt elke vijf minuten zolang Pulse openstaat.
De CLI toont per begrensde selectie eligible en review_only. De bredere onderhoudsmodus
vereist bij toepassing de afzonderlijke bevestiging INVALIDATE_VERIFIED_MAINTENANCE.

```bash
core metadata correct-read-events --limit 100 --dry-run
core metadata correct-read-events --kind maintenance --limit 100 --dry-run
```

Toepassen vereist een expliciete bevestiging:

```bash
core metadata correct-read-events --limit 100 --apply \
  --confirm INVALIDATE_NON_MATERIAL_WATCHER_EVENTS
```

De effectieve event-view sluit gecorrigeerde events uit. De originele auditregel en de
append-only correctie blijven beide bewaard.

Operationele lezers gebruiken deze effectieve historie: de Pulse-telling,
identiteits- en integriteitsanalyse en eventcorrelatie van persoonlijke migratie en
duplicate-quarantaine. Rechtstreeks lezen uit `file_events` is alleen bedoeld voor
auditonderzoek, nieuwe eventregistratie en de correctietool zelf.

## Watcher en scanner zien dezelfde verwijdering

De watcher registreert een verwijdering direct. De polling scanner controleert later
dezelfde opslag als herstelmechanisme en kan hetzelfde ontbrekende pad opnieuw melden.
De Metadata Worker maakt daarom alleen nog een `DELETED`-event wanneer het bestand in
de database nog niet als verwijderd staat. De scanner blijft wel actief als vangnet.

Historische dubbelen kunnen eerst read-only worden onderzocht:

```bash
core metadata correct-duplicate-deletes --limit 100 --dry-run
```

Toepassen vereist een afzonderlijke expliciete bevestiging:

```bash
core metadata correct-duplicate-deletes --limit 100 --apply \
  --confirm INVALIDATE_DUPLICATE_DELETE_OBSERVATIONS
```

Alleen een latere `polling_scanner`-delete met hetzelfde file-ID en bronpad als een
eerdere effectieve `filesystem_watcher`-delete komt in aanmerking. Een tussentijdse
`RESTORED`, `CREATED`, `MOVED` of `RENAMED` blokkeert correctie. De scanner-event blijft
ruw bewaard en krijgt append-only `duplicate_observation`-bewijs; alleen de effectieve
view sluit deze herhaalde waarneming uit.
