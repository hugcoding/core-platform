# CORE-back-up en noodherstel

**Status — ontwerp.** De laptopback-up is ingericht. Voor de NAS zijn de cloudback-up en de hersteltest nog gepland. CORE Werkset wordt de centrale plek voor selectie en beoordeling. De uitbreiding is nog niet gebouwd.

Met dit plan kan Hugo na verlies van een laptop, uitval van de NAS of ransomware de juiste herstelversie kiezen en controleren of CORE weer bruikbaar is.

**Nieuwe laptop en werkende NAS?** Volg de [CORE-herstelhandleiding voor Windows](core-herstelhandleiding.md). Bij verlies of beschadiging van NAS-gegevens volg je de [herstelprocedure](#herstelprocedure) hieronder.

## CORE Werkset als beslispunt

CORE Werkset bepaalt op basis van gebruik, relevantie en vervangbaarheid welke levensfase past. Bij twijfel blijft het bestand op zijn plek en vraagt Werkset om beoordeling.

- **Actief** — Actuele documenten en recente foto's blijven gesynchroniseerd op NAS, in de cloud en op de laptop. Toon per locatie de laatste synchronisatie, ontbrekende kopieën en conflicten. Houd een onafhankelijke back-up aan.
- **Archief** — Bewaar het origineel statisch en doorzoekbaar op de NAS, buiten de actieve synchronisatie en met een versleutelde externe back-up. Bij heractivering blijft het archiefexemplaar intact.
- **Vervangbaar** — Beoordeel periodiek of het bestand nog nodig is en of het opnieuw te verkrijgen is. Vervangbaar betekent dat verwijdering overwogen kan worden.

### Verwijderen in twee stappen

1. **Soft delete** — Na goedkeuring gaat het bestand naar een herstelbare quarantaine. Registreer herkomst, reden, betrokken locaties en uiterste hersteldatum. Herstel moet mogelijk zijn zonder een nieuwere versie te overschrijven.
2. **Hard delete** — Na de wachttijd controleert Werkset opnieuw de vervangbaarheid, eventuele bewaarplichten en de gevolgen voor alle synchronisatielocaties. Vraag afzonderlijke bevestiging voor definitieve verwijdering en registreer de uitkomst. Back-upversies volgen hun eigen bewaarbeleid.

De grens voor recente foto's en de wachttijd voor definitieve verwijdering zijn nog te bepalen. Een verlopen termijn geeft geen toestemming om te verwijderen.

**Kritiek** is een aparte markering. Een lopend contract kan tegelijk actief en kritiek zijn. Een afgesloten belastingjaar kan tegelijk gearchiveerd en kritiek zijn. Toon de werkelijke bescherming los van de gewenste locatie.

### Van voorstel tot herstel

1. **Inventariseer** in de bestaande [actieve Werkset](scrum-95-active-workset-portal.md). Begin met documenten uit de OneDrive-import en de persoonlijke mappen die het actieve beleid toelaat. Controleer eerst welke beleidsversie draait. Een import bewijst geen actuele cloudkopie.
2. **Vergelijk** de locaties van het origineel en de kopieën. Gebruik inhoudshashes waar beschikbaar. Houd verschillende bewerkingen, fotometadata en bijbehorende bestanden bij elkaar. Tel een synchronisatiekopie niet als onafhankelijke back-up.
3. **Stel voor** waar het bestand thuishoort. Toon per item de reden, bron, gewenste bestemming, laatste gecontroleerde back-up en eventuele onzekerheid. Alleen ouderdom is onvoldoende. Een oud paspoortdocument kan bijvoorbeeld nog relevant zijn.
4. **Laat Hugo beslissen.** De eerste versie toont alleen voorstellen en filters. Bestaande beoordelingen blijven intact. Voeg later expliciete goedkeuring en uitvoering via Controlled Execution toe. Controleer vlak voor uitvoering de bron opnieuw.
5. **Controleer het resultaat.** Kopieer eerst, verifieer inhoud en herstelbaarheid en registreer de uitkomst. Bij fouten blijft het origineel staan. Verwijdering uit de actieve cloudmap vereist afzonderlijke toestemming, ook na een geslaagde archivering.

### Eerste oplevering en toetsing

- [ ] Toon in Werkset de huidige locatie, het advies, de reden en de back-updekking. Filter op actief, archief, te beoordelen en ontbrekende bescherming.
- [ ] Test met een lopend contract, een afgesloten belastingjaar en een bestand dat alleen op de NAS staat. Geen van deze tests verplaatst of verwijdert bestanden.
- [ ] Rapporteer aantallen en unieke bytes per categorie, inclusief onbekende bronnen. Vergelijk met de actuele vrije OneDrive-ruimte en reserveer ruimte voor versies en groei.
- [ ] Voeg foto's pas toe na controle van origineelkwaliteit, albumrelaties en toegangsrechten. Beperk iCloud tot expliciet gekozen persoonlijke collecties. Gedeelde gezinsopslag valt buiten de standaardselectie.
- [ ] Test later ook de omgekeerde route. Een gearchiveerd document moet terug te vinden en zonder overschrijven opnieuw actief te maken zijn.

## Huidige bescherming

| Onderdeel | Wat is gecontroleerd? | Wat staat nog open? |
| --- | --- | --- |
| Laptop | Een versleuteld archief is lokaal uitgepakt. Git-commit, handleiding en navigatie kwamen overeen. | Download een versie vanaf OneDrive op een ander apparaat en herhaal de test. |
| Versiebeheer | Bij Windows-aanmelding wordt maximaal één automatische versie per dag gemaakt. | Controleer het logboek bij open Git-wijzigingen en lange sessies zonder nieuwe aanmelding. |
| GitHub | De repository bevat broncode, documentatie en projectskills. | Bescherm ook lokale bestanden die Git niet volgt. |
| NAS | Hyper Backup is geïnstalleerd. Bij de laatste meting was circa 1,4 TB van 4 TB in gebruik. | Meet per map, kies een opslagplan en test herstel buiten productie. |

## Welke gegevens gaan mee?

| Bron | Aanpak | Prioriteit |
| --- | --- | --- |
| PostgreSQL | Exporteer elke CORE-database en bewaar rollen en overige globale objecten apart. Leg de PostgreSQL-versie en vereiste extensies vast. | Kritiek |
| `/volume1/docker/nas-stack` | Selecteer configuratie, lokale secrets, projectexports en bestanden buiten Git. Controleer expliciet of verborgen bestanden zoals `.env` meegaan. | Kritiek |
| `/volume1/docker/core-runtime` | Neem Finance en onvervangbare OCR-bestanden op. Sluit reproduceerbare builds pas uit na controle. | Kritiek |
| `/volume1/data`, persoonlijke mappen en foto's | Bescherm financiële administratie, bronbestanden en originele foto's. Controleer op dubbeltellingen. | Kritiek |
| Redis-volume `nas_redis_data` | Bepaal welke wachtrijen of status verloren kunnen gaan. Test een consistente export of documenteer hoe de gegevens opnieuw ontstaan. | Te bepalen vóór ingebruikname |
| Oude laptoparchieven en media | Beoordeel unieke bestanden afzonderlijk. Sluit alleen aantoonbaar vervangbare downloads, caches en modellen uit. | Selectief |

De Git-bundel op de laptop bevat geen NAS-databases. Bewaar ook het herstelplan buiten de NAS zodat het beschikbaar blijft als de wiki uitvalt.

## Opslag en beveiliging

1. Meet de geselecteerde mappen, de grootte van de database-exports en de dagelijkse wijzigingen. Schat de opslag voor historische versies met een proefback-up. De bezette ruimte op de NAS is geen abonnementsadvies.
2. Gebruik eerst de bestaande abonnementen. Test Duplicati naar een aparte OneDrive-map met een kleine selectie en een proefherstel. Sluit de doelmap uit van import en back-up om herhaling te voorkomen. Overweeg C2 alleen na een aangetoond tekort en akkoord op de kosten.
3. Schakel tweestapsverificatie in. Activeer versleuteling aan de bron bij het maken van de back-uptaak. Bewaar het wachtwoord en eventuele herstelsleutels buiten de NAS en de back-upbestemming.
4. Houd het geheim voor de NAS-back-up gescheiden van de laptopcode `CORE.key`. Controleer vanaf een tweede apparaat of de wachtwoordmanager en herstelcodes bereikbaar zijn. Plaats geen sleutels in Git, Jira of CORE Docs.
5. Streef per kritieke gegevensgroep naar drie kopieën op twee soorten opslag, waarvan één buiten de woning. Voor NAS-bestanden leveren de NAS en de externe back-up samen twee kopieën. Plan een derde onafhankelijke kopie, bijvoorbeeld een versleutelde, losgekoppelde USB-schijf.

## Dagelijkse uitvoering

Voorgestelde tijden in de tijdzone Europe/Amsterdam. Meet tijdens de proef of de taken elkaar niet overlappen.

| Tijd | Taak | Controle bij een fout |
| --- | --- | --- |
| 01.00 | Maak met `pg_dump` een export per database en met `pg_dumpall --globals-only` een export van globale objecten. | Schrijf eerst naar een afgeschermde tijdelijke locatie. Behoud de vorige geslaagde set. |
| 01.30 | Controleer exitcodes, verwachte bestanden, omvang en leesbaarheid van de archieven. Leg tijdstip en checksums vast. | Markeer een onvolledige set als mislukt en stuur een melding. |
| 02.00 | Laat de back-uptaak het geselecteerde archief en de laatste volledige exportset versleuteld opslaan. | Meld een verouderde export afzonderlijk, ook als de overdracht slaagt. |
| Na afloop | Controleer laatste geslaagde versie, vrije ruimte en meldingen. | Onderzoek fouten dezelfde dag en test na correctie opnieuw. |

Gebruik voor PostgreSQL geen gewone kopie van de draaiende datamap als enige herstelbron. Stem bij onderling afhankelijke databases en bestanden een gezamenlijk herstelmoment af. Een leesbaar archief bewijst pas na een proefherstel dat de applicatie ermee kan werken.

**Voorgestelde retentie** is 30 dagelijkse, 12 wekelijkse en 12 maandelijkse herstelpunten. Controleer de werkelijk beschikbare versies na rotatie. Plan maandelijks een integriteitscontrole en elk kwartaal een geïsoleerde hersteltest. Dit bewaarbeleid geldt voor de geplande NAS-taak. Het laptopscript verwijdert geen oude versies.

## Herstelprocedure

1. Isoleer bij een incident de getroffen systemen en voorkom dat bruikbare versies worden overschreven. Noteer het laatst bekende goede tijdstip.
2. Kies een herstelpunt van vóór het incident. Herstel naar een aparte locatie zonder toegang tot productiewachtrijen, mail of externe schrijfinterfaces.
3. Controleer bestandsrechten en checksums. Herstel in een lege testomgeving de benodigde PostgreSQL-rollen, extensies en databases. Controleer de koppeling met bronbestanden en het gekozen Redis-herstelpad.
4. Start de testservices met afzonderlijke instellingen. Controleer aantallen, recente transacties en een representatief document. Voorkom dubbele verwerking van eerder uitgevoerde taken.
5. Leg hersteltijd, gegevensverlies en afwijkingen vast. Schakel pas na akkoord over naar productie. Bewaar de vorige toestand tot de eindcontrole is afgerond.

| Scenario | Gewenste hersteltijd |
| --- | --- |
| Eén verwijderd document | 15 minuten |
| Nieuwe laptop met werkende NAS | 1 uur |
| Beschadigde CORE-installatie | 2 uur |
| Databaseherstel | 4 uur |
| Volledig verlies van de NAS | 24–72 uur, afhankelijk van vervangende hardware en downloadsnelheid |

De tijden zijn testdoelen. Voor dagelijks beschermde NAS-gegevens is het doel maximaal 24 uur gegevensverlies. Meld een ontbrekend herstelpunt zodra die grens wordt overschreden.

## Uitvoering en acceptatie

- [ ] **Inventarisatie** — Per gegevensgroep zijn omvang, wijzigingsvolume, bestemming en uitsluitingen vastgelegd. De kosten zijn goedgekeurd.
- [ ] **Database** — Een export is teruggezet in een lege testdatabase en gecontroleerd met voorbeeldgegevens.
- [ ] **Cloud** — De eerste versleutelde versie is voltooid. Een bestand is met de apart bewaarde sleutel op een tweede systeem hersteld.
- [ ] **Bewaking** — Een gecontroleerde fout levert een melding op. De ouderdom van de laatste database-export wordt apart bewaakt.
- [ ] **Noodherstel** — De kwartaaltest heeft een datum, geteste versie, gemeten hersteltijd en open verbeterpunten.
- [ ] **CORE-integratie** — Toon in Werkset per bestand de laatste geslaagde controle. Geef onbekende dekking apart weer als de back-upsoftware onvoldoende bewijs levert.

## Naslag

- [Duplicati met OneDrive](https://docs.duplicati.com/backup-destinations/file-synchronization-providers/onedrive-destination)
- [Synology C2 Storage en versiebeleid](https://c2.synology.com/en-global/storage/overview)
- [Hyper Backup-instellingen en sleutelbeheer](https://kb.synology.com/en-my/DSM/help/HyperBackup/data_backup_settings?version=7)
- [PostgreSQL-export en herstel](https://www.postgresql.org/docs/current/backup-dump.html)
