# OneDrive en Microsoft Graph Delta

**SCRUM-215** voegt een optionele [NAS-monitor in CORE Pulse](onedrive-monitor.md)
toe. Activering vereist een eigen Graph-aanmelding en een gecontroleerde uitrol.
Hieronder staat de eerdere proef van 21 december 2026.

## Verdeling van taken

De OneDrive-client synchroniseert de laptop met OneDrive. Synology Cloud Sync
synchroniseert alleen voor deze proef de OneDrive-map `/SyncTest` in beide
richtingen met `/volume1/data/Persoonlijk/SyncTest`. Dit staat los van de
[download-only baseline](scrum-76-onedrive-baseline.md).

Het voorstel is om CORE via Microsoft Graph alleen wijzigingen in metadata
te laten volgen. Werkset kan die vergelijken met de NAS-inventaris. Toon
het tijdstip van beide metingen en markeer verschillen eerst als openstaand.
Een vertraagde scan of synchronisatie kan een tijdelijk verschil veroorzaken.
Start vanuit een verschil geen download, OCR, AI-analyse of verwijdering.

## Graph Delta herhalen

Gebruik in Graph Explorer het persoonlijke OneDrive-account met leesrecht
`Files.Read`. Gebruik uitsluitend GET en controleer eerst de mapnaam.

```http
GET https://graph.microsoft.com/v1.0/me/drive/root:/SyncTest?$select=id,name
GET https://graph.microsoft.com/v1.0/me/drive/items/{map-id}/delta?$select=id,name,size,lastModifiedDateTime,deleted
```

1. Vul de gevonden map-ID in. Volg elke `@odata.nextLink` ongewijzigd tot
   de laatste pagina een `@odata.deltaLink` geeft.
2. Gebruik die laatste URL voor de volgende GET. Controleer zonder wijziging
   op een lege lijst. Hernoem vervolgens een eigen proefbestand en vraag de
   wijzigingen opnieuw op met de laatst ontvangen deltalink.
3. Vergelijk de item-ID vóór en na de hernoeming. Bewaar bij automatisering
   de nieuwe deltalink per drive en map pas na succesvolle verwerking van alle
   pagina's. Houd deze URL buiten logs, tickets en documentatie.

Gebruik voor bronherkenning de combinatie van drive-ID en item-ID.
Die identificeert het OneDrive-item. Ze bewijst niet op welk apparaat het
bestand is gemaakt. Een NAS-bestand met dezelfde naam en grootte is hooguit
een kandidaat voor koppeling. Delta geeft de laatste toestand per item en kan
tussenliggende wijzigingen overslaan.

Zie [Microsoft Graph API voor driveItem delta](https://learn.microsoft.com/en-us/graph/api/driveitem-delta?view=graph-rest-1.0).

## Resultaten in SyncTest

Graph Delta gaf na een lege vervolgmeting de nieuwe naam `delta-test.txt.txt`
terug met dezelfde item-ID als `core-38393644-laptop.txt`. Op de NAS stond om
19:13:25 nog de oude naam en om 19:14:46 de nieuwe. De exacte vertraging is onbekend.

Voor de overige proeven is een apart testbestand gebruikt. De tijden lopen
tot de eerste bevestiging op basis van naam, locatie en grootte. De inhoud
is niet vergeleken.

| Proef | Waarneming |
| --- | --- |
| Aanmaken op laptop | Na 17 s op NAS |
| Wijzigen op laptop | Na 54 s aan beide kanten 19 bytes |
| Wijzigen op NAS | Na 6 s aan beide kanten 23 bytes |
| Verplaatsen op laptop | Na 26 s in de nieuwe NAS-map |
| Gelijktijdig wijzigen | Laptop 26 bytes, NAS 28 bytes. Na 35 s aan beide kanten alleen 28 bytes zichtbaar |
| Verwijderen op laptop | Na 6 s ook afwezig in de NAS-testmap |

## Voor koppeling van Actief

Controleer met wegwerpbestanden of beide conflictversies en een verwijderd
bestand daadwerkelijk kunnen worden teruggezet. In de testmap verscheen geen
conflictkopie. Eén meting voorspelt niet welke versie bij een volgend conflict
overblijft. Controleer ook of de NAS-scanner en watcher actuele metadata
leveren voordat Werkset een synchronisatiestatus toont.
