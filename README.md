# Dokumente für Home Assistant

Eine Home-Assistant-App für lokale Dokumentenscans über einen vorhandenen scanservjs-Server: Mehrseiten-PDFs, Vorschau, manuelle Dateinamen und optionale KI-Namensvorschläge über die vorhandene OpenAI-Anbindung in Home Assistant.

Optional stehen am kompatiblen HP-Drucker die Ziele **Dokumente** und **Lexware** bereit. Dokumente sammelt weitere Seiten innerhalb von 60 Sekunden zu einer PDF und speichert danach automatisch mit kurzem KI-Namen. Ein Wechsel zu Lexware schließt die Sammlung sofort; Lexware verwendet die separat eingerichtete Lexware-Upload-App für den direkten Belegupload.

## Installation und Updates

Dieses Repository unter **Einstellungen → Apps → App installieren → Repositories** hinzufügen:

```
https://github.com/niki11euro/home-assistant-document-scanner-app
```

Die App **Dokumente** installieren und die privaten Einstellungen ausschließlich in Home Assistant eintragen. Das Repository enthält nur Programmcode, Standardwerte und synthetische Tests. Keine Dokumente, Zugangsdaten, persönlichen Scanneradressen oder private HA-Konfiguration einchecken.

Die App wird auf dem Home-Assistant-Gerät aus dem Dockerfile gebaut. Eine neue Versionsnummer in `document_scanner/config.yaml` erscheint nach der normalen Repository-Prüfung als App-Update. Ein bloßer Code-Commit ohne Versionsänderung ist keine neue App-Version. Die Installation eines Updates erfolgt über Home Assistants normalen Update-Knopf.

Eine bestehende lokale App hat eine andere App-Identität als die Repository-App. Ihren Datenbestand vor dem Wechsel mit der vorgesehenen einmaligen Datenübernahme sichern und vergleichen; die alte Installation nicht vor der verifizierten Übernahme entfernen. Künftige Updates benötigen keinen zusätzlichen Update-Dienst.

## Datenschutz

Scans und Entwürfe bleiben im privaten App-Datenspeicher, PDFs im konfigurierten lokalen Archiv. Die manuell angeforderte KI-Benennung und der automatische Abschluss einer am Drucker begonnenen Dokumentensammlung übermitteln erkannten Text aller Seiten an die konfigurierte KI. Bei KI-Ausfall wird die PDF mit einem kurzen Ersatznamen lokal gesichert. Das Druckerziel **Lexware** lädt den gestarteten Beleg über die vorhandene Lexware-App hoch. Ein Scan wird ausschließlich durch einen neuen Benutzerauftrag ausgelöst; unklare Ergebnisse werden nicht automatisch wiederholt.

## Entwicklung

```
python -m pip install -r document_scanner/requirements.txt -r document_scanner/requirements-dev.txt
python -m pytest -q document_scanner/tests
node --test document_scanner/tests/test_frontend.js
```

Tests verwenden ausschließlich künstliche Daten und simulierte Geräte.
