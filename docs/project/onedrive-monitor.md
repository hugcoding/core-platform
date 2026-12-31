# OneDrive-monitor in CORE Pulse

SCRUM-215 ondersteunt SCRUM-180. De worker meet dagelijks vanaf 13.20 uur
(Europe/Amsterdam), ook na januari. Een late start haalt alleen vandaag in.
Een waarschuwing of meetfout wordt na twee minuten opnieuw gecontroleerd.
PostgreSQL bewaart het tweede resultaat of de eerste geslaagde meting.
Pulse toont 31 recente dagen en telt 1 t/m 30 januari 2027 afzonderlijk.
De nulmeting op 31 december telt niet mee. Gemiste dagen blijven zichtbaar.

## Voorbereiding

Maak een eigen openbare Microsoft-app voor persoonlijke accounts, met
[public client flows](https://learn.microsoft.com/en-us/entra/identity-platform/scenario-desktop-app-registration)
en alleen het gedelegeerde bestandsrecht Files.Read. Dit recht kan meer
bestanden lezen dan Actief. De worker beperkt de verzoeken tot metadata
onder Persoonlijk/Actief. De aanmelding gebruikt offline toegang.
Zet alleen de Application (client) ID als CORE_ONEDRIVE_CLIENT_ID in de
NAS-stack .env. Gebruik geen client secret. Het besloten Docker-volume
onedrive_state bevat de MSAL-cache met vernieuwbare tokens. Beperk toegang
tot de Docker-host en neem deze cache niet op in gewone exports.
Deel de aanmeldcode alleen met het officiële Microsoft-aanmeldscherm.

## Handmatige uitrol na merge

Controleer eerst de actuele databaseback-up en de juiste database.
Stop na elke mislukte stap. Laat de Codex-controle actief.

```sh
cd /volume1/docker/nas-stack
core git pull
d=/usr/local/bin/docker
$d compose --profile onedrive config --quiet
$d compose build dashboard onedrive_monitor
$d compose run --rm --no-deps onedrive_monitor login
$d compose run --rm --no-deps onedrive_monitor check
```

Meld je in de browser aan met het juiste persoonlijke account. Controleer
het Graph-aantal tegen de actuele selectie (nulmeting 28). Bij een afwijking
eerst de oorzaak vaststellen. De migratie voegt alleen een tabel toe.

```sh
$d exec -i postgres psql -X -v ON_ERROR_STOP=1 -1 -U hugo -d nasdb_test < database/migrations/20261231_onedrive_monitor.sql
$d compose up -d --no-deps dashboard
$d compose ps dashboard
```

Wacht op healthy. Start vervolgens de monitor en controleer de eerste dagmeting.

```sh
$d compose up -d --no-deps onedrive_monitor
$d compose ps onedrive_monitor
$d compose logs --tail 10 onedrive_monitor
curl -fsS http://192.168.68.105:8080/api/v1/onedrive-monitor
```

Controleer in Pulse ook de services, volledige scan en wachtrijen.
Schakel Codex pas uit na een geplande meting met status ok, bevestigde
PostgreSQL-opslag, correcte Pulse-weergave en overeenkomst van de aantallen.
Een login of handmatige Graph-check alleen volstaat niet. Bij storing
`$d compose stop onedrive_monitor` uitvoeren. Behoud historie en Cloud Sync.
Bij verlopen of ingetrokken toestemming de login en check herhalen met de
worker gestopt, daarna opnieuw starten. De eerste opgeslagen meting per dag blijft staan.

## Interpretatie

De worker vraagt dagelijks een nieuwe, mapgebonden
[Delta-inventaris](https://learn.microsoft.com/en-us/graph/api/driveitem-delta)
op. Bij een niet-ondersteunde mapaanroep volgt hij de children-pagina's onder
Actief. De volledige OneDrive-root wordt nooit geïnventariseerd.
Pad en grootte worden vergeleken. Gelijke grootte bewijst geen gelijke inhoud.
Te beoordelen en XML blijven buiten de verwachte selectie.
Terugkeer wordt herkend op bronpaden van geregistreerde duplicaatquarantaine.
Conflictbestandsnamen zijn signalen. Logfouten van Cloud Sync kunnen andere taken
betreffen. Een ontbrekend of verouderd log geeft een onvolledige meting.
Een dagmeting kan tussentijdse wijzigingen missen. Herstelbaarheid en de
Windows-client vereisen aparte proeven. De monitor wijzigt geen documenten.
