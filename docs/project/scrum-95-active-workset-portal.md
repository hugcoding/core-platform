# SCRUM-95 — Virtuele actieve werkset in het CORE-portaal

## Doel

De eerste persoonlijke CORE-werkruimte toont actieve documenten direct vanuit
de database, terwijl de bestanden nog veilig op hun bestaande locatie blijven.
Dit ondersteunt de gekozen geleidelijke migratie: eerst overzicht en controle,
daarna pas goedgekeurde fysieke organisatie.

```mermaid
flowchart LR
    S["Bestaande opslag"] --> C["CORE bepaalt lifecycle"]
    C --> V["Virtuele actieve werkset"]
    V --> P["CORE-portaal"]
    C --> R["Latere review en doelpadvoorstellen"]
    R --> M["Gecontroleerde fysieke migratie"]
```

## MVP

Na deployment is de werkset beschikbaar op:

```text
http://192.168.68.105:8080/coreworkset
```

De pagina biedt:

- standaard alleen actieve golden records;
- totalen voor actief, inactief en beoordelen;
- zoeken op bestandsnaam of huidig pad;
- filters voor lifecycle en PDF, DOCX of XLSX;
- filter op de door CORE voorgestelde documentfamilie;
- activiteitstijdstip, reason-code en confidence;
- huidige fysieke locatie en kopieerbaar Windows SMB-pad;
- geaccepteerde classificatie wanneer die beschikbaar is;
- een eerlijke melding wanneer classificatie nog ontbreekt;
- paginering en een mobiele weergave voor iPhone.

De API is `GET /api/v1/workset`. Filters zijn begrensd en worden uitsluitend als
parameters aan SQL doorgegeven. Zonder reviewfeatureflag meldt de response
`database_writes: false`; bestandsmutaties en directe modelupdates zijn altijd
`false`.

## Veiligheidsgrens

Het portaal verplaatst, kopieert, archiveert of verwijdert niets. Het getoonde
SMB-pad is alleen een verwijzing naar de bestaande locatie. Een toekomstige
migratie-engine krijgt een apart plan-, review-, apply- en rollbackcontract.

## Interactieve beoordeling in acceptatie

Het portaal toont doelpadvoorstellen uit SCRUM-96. Per actief golden record zijn
vier auditbare antwoorden beschikbaar: `Akkoord`, `Later`, `Niet akkoord` en
`Overslaan`. De voorgestelde familie kan vóór opslag worden gecorrigeerd en een
korte notitie is optioneel.

Beoordelingen worden append-only opgeslagen in `document_review_events`.
`v_latest_document_review` toont het laatste oordeel, terwijl eerdere oordelen
behouden blijven en via `supersedes_event_id` zijn verbonden. Iedere opslag
bevat documentidentiteit, golden-recordgroep, contenthash, het getoonde
voorstel, confidence, reason-code, contractversie, reviewer en timestamp.
Retries zijn veilig door een unieke idempotency key.

Een geaccepteerde familiecorrectie krijgt in de portaalprojectie voorrang op
het oorspronkelijke CORE-familievoorstel. Daardoor wijzigen het zichtbare
familielabel, het familiefilter en het opnieuw berekende virtuele doelpad direct
naar de menselijke keuze. Het oorspronkelijke voorstel blijft ongewijzigd in
de revieweventhistorie aanwezig. Deze projectie verplaatst nog steeds niets.

Na het opslaan blijft de pagina op dezelfde scrollpositie met dezelfde filters
staan. Alleen de beoordeelde kaart wordt gericht bijgewerkt met het nieuwe
oordeel en eventueel herberekende virtuele doelpad. In het standaardfilter
`Nog te beoordelen` verdwijnt deze kaart daarna uit de wachtrij. Het document
blijft beschikbaar via `Beoordeeld` en `Alle oordelen`. Hiermee blijft een
reeks beoordelingen rustig uitvoerbaar zonder telkens de volledige werkset te
laden of beoordeelde kaarten opnieuw tegen te komen.

De beoordeelde weergave heeft aanvullende filters voor `Akkoord`, `Later`,
`Niet akkoord` en `Overgeslagen`, met compacte tellers. `Historie` opent per
document alle append-only reviewevents inclusief reviewer, datum, familie en
notitie. CSV- en JSON-export leveren dezelfde handmatige beslissingen voor
controle of latere batchanalyse. Labels onderscheiden expliciet het
`CORE-voorstel` van het `Menselijk oordeel`; een toekomstig AI-advies krijgt
een eigen provenance-label en wordt niet met één van beide vermengd.

Een beoordelaar kan ook gestructureerd een nieuwe Nederlandse categorie,
documentfamilie of doelpad voorstellen en de reden in de notitie vastleggen.
Deze velden komen append-only in `v_document_taxonomy_refinement_queue`. Ze
wijzigen het canonieke contract, bestanden en modellen nooit automatisch.

Categorie en documentfamilie zijn afzonderlijke menselijke oordelen. De portal
toont per document maximaal vijf deterministisch gekozen familieopties op basis
van huidig voorstel, categorie, bestandsnaam en pad. `Meer…` opent een zoekbare
lijst met alle configuration-driven families die bij de gekozen categorie
passen. De gebruikte taxonomyversie en selectiemethode worden via de API
geleverd; er wordt hiervoor geen LLM gebruikt. Ook categoriecorrecties blijven
append-only onderdeel van de volledige reviewhistorie.

`needs_review` is uitsluitend een workflowstatus en verschijnt niet als
inhoudelijke categorie. Wanneer het doelpadcontract nog geen categorie vindt,
maakt de portal een eerste laag-confidence voorstel uit verklaarbare pad- en
bestandsnaamsignalen. Zonder bruikbaar signaal gebruikt de persoonlijke pilot
expliciet `Persoonlijk & Identiteit` als lage-confidence scopefallback.

Het overzicht toont in de prominente reviewkaart het aantal documenten binnen
de actuele filters. Lifecycleconflicten blijven als afzonderlijke kleinere
indicator zichtbaar. Reviewbesluiten gebruiken onderscheidende labels:
`Uitgesteld` betekent later opnieuw beoordelen; `Niet beoordelen` betekent dat
het document bewust buiten deze beoordelingsstroom is gehouden.

```mermaid
flowchart LR
    P["Portaal toont CORE-voorstel"] --> H["Hugo beoordeelt of corrigeert familie"]
    H --> E["Append-only reviewevent"]
    E --> B["Latere batchanalyse"]
    B --> V["Nieuwe regel- of modelversie vergelijken"]
    E -.-> N["Geen bestandsmutatie"]
    E -.-> M["Geen directe modelupdate"]
```

Deze opslaggrens is voorbereid voor de toekomstige documentquiz uit
[SCRUM-94](https://hugohoogendoorn.atlassian.net/browse/SCRUM-94). De quiz zelf
blijft op backlog; SurveyJS, dagelijkse vragen en gamification vallen buiten
deze portaluitbreiding.

## Deployment

Na merge en pull:

```bash
docker exec -i postgres psql -v ON_ERROR_STOP=1 -U hugo -d nasdb_test \
  < database/migrations/20260811_add_document_review_events.sql
```

Zet voor ACC in `.env`:

```dotenv
CORE_REVIEW_WRITES_ENABLED=true
CORE_REVIEWER=hugo
```

Herbouw daarna het dashboard:

```bash
docker compose up -d --build dashboard
```

Zonder de featureflag blijft de portal backward-compatible read-only. De
container en gedeelde volume-mount blijven read-only; alleen de begrensde
PostgreSQL-INSERT voor menselijke reviewevents wordt geactiveerd.

De bestaande Pulse-pagina blijft beschikbaar en bevat een shortcut naar de
werkset. Een MkDocs-rebuild is alleen nodig wanneer de bijgewerkte documentatie
direct in de permanente Wiki moet verschijnen.

## SCRUM-168 — Lokale AI voor Werkset

De Werkset-worker gebruikt een eigen configuratie. Finance en de algemene zoekfunctie behouden hun instellingen. De DNS-naam is een controle op het verwachte netwerkadres. DNS en het IP-adres bewijzen de identiteit van de laptop niet. De verbinding gebruikt HTTP binnen het thuisnetwerk, zonder TLS. Stel de poort nooit open op internet.

| Instelling | Standaardwaarde |
| --- | --- |
| `CORE_WORKSET_AI_ENDPOINT` | `http://ai.home.arpa:11434/v1` |
| `CORE_WORKSET_AI_EXPECTED_IP` | `192.168.68.102` |
| `CORE_WORKSET_AI_MODEL` | `qwen3.5:4b` |

De worker accepteert voor deze naam uitsluitend het verwachte privé-IPv4-adres en gebruikt dat rechtstreeks voor het verzoek. Bij een laptopwissel moeten de DHCP-reservering, DNS, het verwachte adres en de firewall overeenkomen. Andere endpoints gebruiken de bestaande lokale provider. De speciale Ollama-route volgt geen redirects en gebruikt geen externe proxy.

Het antwoord moet aan het voorstelmodel voldoen. De bestaande validatie van taxonomie en levenscyclus blijft van toepassing. Een correct formaat garandeert geen feitelijke juistheid. Menselijke beoordeling blijft nodig.

### Ingebruikname en herstel

1. Controleer vooraf de bestaande wachtrij, het oude image en de actieve instellingen. De nieuwe variabelen vervangen de gedeelde model- en endpointinstellingen voor deze worker. Automatische selectie uitschakelen stopt geen reeds ingeplande taken.
2. Test in een tijdelijke container met een fictieve sollicitatiebrief en een document zonder bewijs. Verwacht een voorstel voor de brief en onthouding bij het tweede document.
3. Na expliciet akkoord op verwerking, vanuit de gecontroleerde NAS-repository met de nieuwe versie, bouw en vervang alleen de Werkset-worker met `docker compose up -d --no-deps --build workset_ai_worker`. Controleer de actieve instellingen, heartbeat en taakstatussen. Bekijk geen documentinhoud in logs.
4. Stop bij fouten met `docker compose stop workset_ai_worker`. Herstel de vorige image en Compose-configuratie. Start pas opnieuw nadat het oude adres als vertrouwd is geverifieerd. Laat bestaande beoordelingen en wachtrijtaken intact.

### Praktijktest op de NAS

Open [CORE Werkset](http://core.home.arpa:8080/coreworkset). Kies één testdocument zonder lopende opdracht, klik op **Vraag AI-voorstel aan** en controleer daarna **Bekijk AI-voorstel**. Houd Nitro en Ollama beschikbaar. Een voorstel vereist beoordeling. Een geldig JSON-formaat garandeert geen feitelijk juiste toelichting.

- **DNS en toegang** — De NAS en het Docker-netwerk moeten de lokale naam kunnen opzoeken. De adapter controleert het IPv4-adres en gebruikt dat voor de verbinding omdat Ollama de alias als HTTP-host weigerde. Beperk TCP 11434 op Nitro tot de NAS en het vertrouwde privéprofiel.
- **AI** — De eerste productietaak leverde een voorstel op. Bij een verouderde capaciteitsmelding controleer je de Redis-heartbeat. De worker serialiseert samengestelde CPU-gegevens als JSON voordat hij de status in Redis opslaat.
- **OCR** — Vier bestaande taken hadden eerst tekstherkenning nodig. De reserveringsquery vergrendelt uitsluitend de taakrij. Controleer bij `waiting_for_ocr` eerst de OCR-taak. Bij `waiting_for_cpu` wacht de worker op voldoende capaciteit. Dien de taak niet opnieuw in.
- **Herstel** — Voor de uitrol zijn de vorige images lokaal bewaard met de tags `core-finance-ai:pre-scrum168` en `core-finance-ocr:pre-scrum168`. Behoud het oorspronkelijke Compose-project en de Finance-override bij herstel. Controleer het doeladres voordat taken hervatten.

Zie [SCRUM-168](https://hugohoogendoorn.atlassian.net/browse/SCRUM-168), [PR 245](https://github.com/hugcoding/core-platform/pull/245) en [PR 246](https://github.com/hugcoding/core-platform/pull/246).
