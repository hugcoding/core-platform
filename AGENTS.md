# CORE Development Instructions

## Werkwijze

- Werk agentic binnen de afgesproken scope. Onderzoek de bestaande ingang, volg de implementatie en hergebruik geschikte functies, scripts en tests.
- Lever kleine verticale slices op. Rond de kleinste zinvolle wijziging af via de normale ingang, met geautomatiseerde verificatie van het gewijzigde gedrag.
- Gebruik GitHub voor branches, diffs en PR-review. Koppel aan een bestaand Jira-item waar van toepassing. Wijzig Jira alleen met opdracht. Merge en productiedeployment verlopen handmatig.
- Gebruik de repository als technische bron. Kies bij een specifieke taak de passende CORE-skill onder `.agents/skills/`.

## Context en afronding

- Hanteer maximaal 100.000 contexttokens per chat. Plan de overdracht op tijd als de resterende slice en verificatie niet binnen die grens passen.
- Gebruik als werkverdeling circa 60–70% van het beschikbare taakbudget voor analyse en implementatie en circa 30–40% voor testen, foutcorrectie en afronding.
- Start bij circa 60% gemeld verbruik van het korte gebruiksvenster geen nieuwe slice. Stabiliseer de huidige wijziging, voer de nodige controles uit en draag open werk over. Als de meting niet beschikbaar is, gebruik de beschikbare contextinformatie en vermeld dat het vensterverbruik onbekend is.
- Stop vóór een risicovolle of half-afgeronde wijziging als de resterende ruimte onvoldoende is. Laat de werkboom in een consistente, uitlegbare toestand achter.
- Sluit af met wat is onderzocht en gewijzigd, welke controles zijn uitgevoerd en welke nog ontbreken. Geef onder **Taken voor Hugo** de open beslissingen of handmatige stappen, met zo nodig exacte commando’s, de bedoelde omgeving en de controle na afloop.
