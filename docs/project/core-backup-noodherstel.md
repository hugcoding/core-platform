# CORE-back-up en noodherstel

**Status — ontwerp.** De laptopback-up is ingericht. Voor de NAS zijn de cloudback-up en de hersteltest nog gepland. Er is nog geen C2-abonnement gekozen.

Met dit plan kan Hugo na verlies van een laptop, uitval van de NAS of ransomware de juiste herstelversie kiezen en controleren of CORE weer bruikbaar is.

**Nieuwe laptop en werkende NAS?** Volg de [CORE-herstelhandleiding voor Windows](core-herstelhandleiding.md). Bij verlies of beschadiging van NAS-gegevens volg je de [herstelprocedure](#herstelprocedure) hieronder.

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
2. Vergelijk de kosten van Synology C2 Storage Advanced in Frankfurt met het beschikbare budget. Kies de regio en het abonnement pas na akkoord. Advanced is voorgesteld vanwege het instelbare bewaarbeleid.
3. Schakel tweestapsverificatie in. Activeer versleuteling aan de bron bij het maken van de Hyper Backup-taak. Bewaar het wachtwoord en de gedownloade herstelsleutel buiten de NAS en de back-upbestemming.
4. Houd de Hyper Backup-sleutel gescheiden van de laptopcode `CORE.key`. Controleer vanaf een tweede apparaat of de wachtwoordmanager en herstelcodes bereikbaar zijn. Plaats geen sleutels in Git, Jira of CORE Docs.
5. Streef per kritieke gegevensgroep naar drie kopieën op twee soorten opslag, waarvan één buiten de woning. Voor NAS-bestanden leveren de NAS en C2 samen twee kopieën. Plan een derde onafhankelijke kopie, bijvoorbeeld een versleutelde, losgekoppelde USB-schijf.

## Dagelijkse uitvoering

Voorgestelde tijden in de tijdzone Europe/Amsterdam. Meet tijdens de proef of de taken elkaar niet overlappen.

| Tijd | Taak | Controle bij een fout |
| --- | --- | --- |
| 01.00 | Maak met `pg_dump` een export per database en met `pg_dumpall --globals-only` een export van globale objecten. | Schrijf eerst naar een afgeschermde tijdelijke locatie. Behoud de vorige geslaagde set. |
| 01.30 | Controleer exitcodes, verwachte bestanden, omvang en leesbaarheid van de archieven. Leg tijdstip en checksums vast. | Markeer een onvolledige set als mislukt en stuur een melding. |
| 02.00 | Laat Hyper Backup de geselecteerde bestanden en de laatste volledige exportset naar C2 kopiëren. | Meld een verouderde export afzonderlijk, ook als de overdracht slaagt. |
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
- [ ] **CORE-integratie** — Onderzoek welke gegevens Hyper Backup beschikbaar stelt. Ontwerp daarna een dashboard en de voorgestelde opdrachten `core backup status`, `health`, `database`, `verify` en `history`. Deze opdrachten bestaan nog niet.

## Naslag

- [Synology C2 Storage en versiebeleid](https://c2.synology.com/en-global/storage/overview)
- [Hyper Backup-instellingen en sleutelbeheer](https://kb.synology.com/en-my/DSM/help/HyperBackup/data_backup_settings?version=7)
- [PostgreSQL-export en herstel](https://www.postgresql.org/docs/current/backup-dump.html)
