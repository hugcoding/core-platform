---
name: core-finance
description: >-
  Werk aan CORE Finance-import, banktransacties, classificatie, gebeurtenisherkenning, accordering en audit.
---

# core-finance

- Begin in [core/finance](../../../core/finance) en volg het relevante pad naar de [worker](../../../finance_worker.py) of het dashboard. Gebruik de toepasselijke Finance-pagina onder [docs/project](../../../docs/project) om de gebruikersstap en gegevensopslag te vinden.
- Volg bij herkenning de bestaande CORE-regels, de eventuele LLM-route en het onderscheid tussen een voorstel en een akkoord. Controleer bij een gewijzigde reviewflow welke resultaten automatisch terugkomen, welke keuze auditbaar wordt opgeslagen en hoe dezelfde regel opnieuw wordt toegepast. Zie [herkenningsregels en accordering](../../../docs/project/finance-recognition-review.md).
- Verifieer wijzigingen via de toepasselijke `test_finance*`-tests in [tests](../../../tests), inclusief de dashboardtest bij gewijzigd UI-gedrag. Gebruik de [Finance-integratiestack](../../../tests/integration/finance/compose.yml) als opslag of service-interactie deel uitmaakt van de slice.
