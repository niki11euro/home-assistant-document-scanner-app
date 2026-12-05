# Dokumente für Home Assistant Privat

Eine eigene Home-Assistant-App für den vorhandenen scanservjs-Flachbettscanner.

1. **Scannen** erstellt einen Entwurf mit Seitenvorschau.
2. **Weitere Seite scannen** ergänzt dasselbe Dokument.
3. Dateinamen selbst eingeben oder ausdrücklich **KI-Namen vorschlagen** wählen.
4. Den Namen prüfen und **Speichern** wählen.
5. Unter **Deine Dokumente** direkt unter dem Scan- und Benennungsbereich den Scan wiederfinden. Gespeicherte PDFs öffnen oder herunterladen; einen noch nicht gespeicherten Scan mit **Weiter bearbeiten** fortsetzen. Die neuesten Dokumente stehen zuerst.

Nach dem Speichern bietet die Bestätigung einen direkten Link zum PDF. Gespeicherte PDFs und befüllte Entwürfe stehen gemeinsam in einer einzigen Liste. Ein gespeicherter Scan bleibt auch nach dem Schließen oder Neuladen der Oberfläche in der Übersicht erhalten.

Während eines aktiven Scans prüft die Oberfläche den Fertigstatus alle 0,7 statt 1,8 Sekunden. Das verkürzt die Anzeigeverzögerung; die mechanische Scanzeit des Geräts bleibt davon unberührt. Es werden ausschließlich Statusabfragen wiederholt, niemals Scanaufträge.

Neue Seiten werden mit 300 dpi in Farbe gescannt. Die App-Einstellung `scan_resolution` erlaubt bei Bedarf auch 200 dpi. Die Auflösung bereits erfasster Seiten wird nicht verändert.

Die Auflösung wird pro Seite gespeichert. Vorhandene Seiten ohne diese Metadaten gelten weiterhin als 300 dpi. Mehrseitige PDFs behalten dadurch auch bei unterschiedlichen Auflösungen die richtige physische Seitengröße. Bereits gespeicherte PDFs werden nicht neu erzeugt.

Die dauerhafte Ablage ist `/share/Privat/Dokumente`. Die vorhandene Samba-share-App macht diesen Ordner innerhalb ihrer bestehenden `share`-Freigabe auch als Netzlaufwerk erreichbar. Ein eigener Unterordner hat dieselben Samba-Zugriffsrechte wie die bestehende Freigabe und ist keine zusätzliche Sicherungskopie.

Die KI-Funktion verwendet `ai_task.openai_ai_task_general_api` über die vorhandene OpenAI-Integration in Home Assistant. Der OpenAI-Schlüssel wird weder kopiert noch in dieser App gespeichert. Der KI-Button und der automatische Abschluss einer am Drucker begonnenen Sammlung übermitteln lokal erkannten Text aller Seiten an die vorhandene Cloud-KI. Ein manueller Name funktioniert auch ohne KI.

## Scantaste am HP-Drucker

Optional registriert die App zwei lokale Scan-Ziele: **Dokumente** und **Lexware**. Der Mac und HP ePrint werden dafür nicht benötigt. Nur ein neues, zum eigenen Ziel gehörendes Scan-Ereignis mit bestätigter Auswahl startet einen Auftrag. Neustarts und Wiederverbindungen übernehmen alte Ereignisse ausschließlich als Ausgangsstand; sie starten keinen Scan.

**Dokumente** sammelt mehrere Seiten direkt am Drucker: Erste Seite scannen, nächste Seite auflegen und erneut Dokumente wählen. Jeder weitere Scan vor Ablauf von 60 Sekunden nach dem letzten abgeschlossenen Scan ergänzt dasselbe Dokument. Während ein Scan läuft, verstreicht die Abschlussfrist nicht. Nach 60 Sekunden Pause werden alle Seiten automatisch mit einem kurzen KI-Namen als eine PDF gespeichert. Die App muss dabei nicht geöffnet sein.

Ein Wechsel zum Druckerziel **Lexware** schließt die bisherige Dokumentensammlung sofort, auch vor Ablauf der Minute. OCR, KI-Benennung und PDF-Speicherung laufen unabhängig im Hintergrund, sodass der Lexware-Scan nicht auf die KI warten muss. Der nächste Dokumente-Scan beginnt danach ein neues Dokument.

KI-Namen folgen dem Muster `Dokumentdatum_Dokumentart_Absender_Anlass.pdf`, soweit die Angaben tatsächlich erkennbar und zur Unterscheidung nötig sind. Maximal 64 Zeichen und 96 UTF-8-Bytes einschließlich `.pdf`; fehlende Angaben und Wiederholungen entfallen. Beispiel: `2026-12-05_Gewerbeummeldung_Gemeinde.pdf`. Bei nicht verfügbarer KI wird die vollständige PDF unter `Scan_YYYY-MM-DD_HHMMSS.pdf` gesichert. Gleiche Namen erhalten einen kurzen Zählzusatz, bestehende Dateien bleiben unangetastet.

Fehlerhafte oder unterbrochene Seitenscans werden nicht still als vollständiges Dokument gespeichert. Die vorhandenen Seiten bleiben als Entwurf zur Prüfung erhalten. Ein Neustart wiederholt keinen Scan; fertig erfasste Sammlungen können ihren Abschluss fortsetzen. Bereits vor dieser Version bestehende manuelle Entwürfe werden nicht automatisch verarbeitet.

Wer einen gesammelten Drucker-Entwurf in der App aktiv bearbeitet (weitere Seite, KI-Vorschlag oder Speichern), übernimmt ihn zur manuellen Bearbeitung und hält den automatischen Abschluss an. Die sonstige manuelle Mehrseitenfunktion bleibt erhalten.

 **Lexware** verwendet den vorhandenen Ablauf der Lexware-App für einen einzelnen Beleg mit direktem Upload. Die lokale API benötigt einen eigenen App-Zugang, keinen kopierten Lexware-Anbieterschlüssel. Beide Scanprofile bleiben getrennt konfiguriert.

Anfragen während eines laufenden Vorgangs werden abgewiesen, nicht für später vorgemerkt. Scan- oder Uploadversuche werden bei unklarem Ausgang niemals automatisch wiederholt. Beide Oberflächen weiterhin nicht gleichzeitig für denselben Scanner verwenden; ein nahezu zeitgleicher Start in der separaten Lexware-Oberfläche lässt sich allein durch diese App nicht vollständig ausschließen. Die HP-Anbindung gibt keinen zusätzlichen Port frei.

`hp_panel_enabled` erst nach Einrichtung des Druckers und der internen Lexware-Verbindung aktivieren. Vor dem Abschalten oder Entfernen meldet die App ausschließlich ihre eigenen Ziele ab. Ein erfolgreicher Registrierungsstatus bestätigt noch keinen echten Scan per Druckertaste.

## Installation als private lokale App

Den App-Ordner vollständig unter `/local_apps/document_scanner` ablegen. Danach die App-Liste neu laden, die lokale App **Dokumente** installieren und konfigurieren. Die App hat ausschließlich Home-Assistant-Ingress und keinen freigegebenen Netzwerkport. Die Oberfläche ist auf Home-Assistant-Administratoren beschränkt.

Scanner-URL und exakte Scannerkennung aus der vorhandenen Scanner-Einrichtung übernehmen. Die Scannerkennung kann eine lokale Geräteadresse enthalten; sie gehört nur in die privaten App-Einstellungen, nicht in veröffentlichte Dateien. `scan_enabled` erst nach dieser Konfiguration aktivieren. Vor einem echten Scan ein Dokument auflegen und den Scan ausdrücklich selbst starten.

Der private App-Status und die Entwürfe liegen unter `/data`. Ein Backup dieser App umfasst nicht automatisch die PDF-Dateien unter `/share`. Bei Sicherung oder Wiederherstellung beide Bereiche gemeinsam berücksichtigen. Bestehende Belegarchive und Scanner-Aufträge anderer Apps bleiben eigenständige Abläufe; den Scanner jeweils nur in einer Oberfläche benutzen.

## Einmaliger Wechsel zur Repository-App

Der lokale Slug und der Repository-Slug sind unterschiedliche Apps. Vor dem Wechsel alle laufenden Vorgänge abschließen. Ein ausdrücklich angeforderter Ingress-Administrationsaufruf `POST /api/migration/export` mit gültigem CSRF-Token erzeugt eine temporäre Transportdatei im bestehenden privaten Share. Dabei wird die Scantaste abgemeldet und die alte App gegen weitere Änderungen gesperrt. Ein Neustart der alten App hebt die Sperre auf, falls der Wechsel abgebrochen wird.

Der Export umfasst nur das konsistente Dokumentenjournal, gespeicherte Seiten/OCR-Daten und die eigene HP-Zielzuordnung. App-Optionen und Zugangsdaten gehören nicht zum Export. Die vorhandenen Archiv-PDFs bleiben an ihrem bisherigen Ort.

Die neue Repository-App zunächst nicht starten. Private Optionen innerhalb Home Assistant übernehmen und ausschließlich den bestätigten Dateinamen sowie den SHA-256-Wert des Exports als `migration_import_file` und `migration_import_sha256` eintragen. Der Import akzeptiert nur ein leeres Ziel und überschreibt keinen vorhandenen Bestand. Alte und neue App dürfen den HP-Empfang nicht gleichzeitig betreiben.

Nach erfolgreicher Übernahme Dokument-IDs, Seiten, DPI und Archiv-PDF-Prüfsummen vergleichen. Danach die beiden Importoptionen leeren und erst anschließend die exakt zugehörige temporäre Transportdatei entfernen. Die alte App und vorhandene Sicherungen bis zur bestätigten Übernahme erhalten. Ein unterbrochener Import bleibt zur Prüfung gesperrt und wird nicht automatisch wiederholt.

## Prüfung

Synthetische Tests über `python -m pytest -q tests`; JavaScript zusätzlich mit `node --check static/app.js` prüfen. Reale Dokumente, Scanner-Aufrufe und Cloud-Anfragen gehören nicht in die Tests. Die lokale Entwicklung und eine erfolgreiche Containerinstallation belegen noch keinen erfolgreichen echten Scan.
