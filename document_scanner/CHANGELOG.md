# 0.3.1 — 14. Dezember 2026

- Beim Zurückkehren zur sichtbaren Dokumente-Oberfläche wird der Status auch bei aktivierter HP-Scantaste, belegtem Scanner oder automatischer Dokumentverarbeitung aktualisiert.
- Die bestehenden Abfrageintervalle werden danach fortgesetzt; ausgeblendete Seiten und pausierte Abfragen bleiben angehalten. Es werden ausschließlich Statusdaten abgefragt.

# 0.3.0 — 5. Dezember 2026

- Mehrere Scans am Druckerziel Dokumente ergeben eine gemeinsame PDF. Nach jedem erfolgreichen Seitenscan beginnt eine neue 60-Sekunden-Pause bis zum automatischen Abschluss.
- Ein Wechsel zum Druckerziel Lexware schließt die Dokumentensammlung sofort. KI und PDF werden im Hintergrund verarbeitet, während Lexware unabhängig scannen kann.
- Automatische KI-Benennung mit präziser Dokumentart, kurzem Absender und optionalem Anlass: maximal 64 Zeichen und 96 UTF-8-Bytes einschließlich .pdf. Unbekannte Angaben und Wiederholungen entfallen.
- Alle Seiten werden bei der Texterkennung für den Namensvorschlag berücksichtigt. Wenn die KI ausfällt, wird eine vollständige PDF unter einem kurzen eindeutigen Scannamen gespeichert.
- Persistente Sitzungen überstehen einen Neustart ohne erneute Scans. Fehlerhafte Seiten bleiben zur Prüfung offen; Dateikollisionen überschreiben keine bestehenden PDFs.
- Manuelle Bearbeitung in der App übernimmt einen gesammelten Entwurf und beendet dessen automatische Speicherung. Gespeicherte PDFs und manuelle Dateinamen bleiben unverändert.

# 0.2.2 — 5. Dezember 2026

- Die Computerauswahl am HP Deskjet 3050A zeigt kurze, unterschiedliche Zielnamen: Dokumente und Lexware.
- Die interne Eigentümerkennung bleibt getrennt vom sichtbaren Computernamen, damit ausschließlich eigene Ziele verwaltet werden.
- Bereits registrierte eigene Ziele werden kontrolliert übernommen; fremde Ziele bleiben erhalten.

# 0.2.1 — 5. Dezember 2026

- Einmaliger, ausdrücklich gestarteter Datenexport und geprüfter Import für den Wechsel von einer lokalen App zur offiziellen Repository-App.
- Konsistentes SQLite-Abbild und vorhandene Seiten bleiben erhalten; Optionen, Zugangsdaten und Schlüssel werden nicht exportiert.
- Import ausschließlich in eine leere Ziel-App, mit bestätigter SHA-256-Prüfsumme, Dateiliste und Rückweg zur unveränderten alten App.
- Der Wechsel benötigt keinen zusätzlichen Update-Dienst; künftige Versionen werden über Home Assistants normalen App-Updateweg installiert.

# 0.2.0 — 5. Dezember 2026

- Optionale lokale HP-Scanziele HA Dokumente und HA Lexware; vorhandene Scan-Abläufe bleiben getrennt.
- Dokumente vom Drucker erscheinen als Entwurf, Lexware-Belege werden durch die vorhandene App direkt hochgeladen.
- Persistente Ereigniszuordnung, keine Wiederholung alter Ereignisse nach Neustart und keine automatischen Scan-/Upload-Wiederholungen.
- 300 dpi als Standard, bestehende DPI-Metadaten und gespeicherte PDFs bleiben erhalten.
- Druckerstatus in der Oberfläche; nur Statusabfragen während die Seite sichtbar ist.

# 0.1.3 — 5. Dezember 2026

- Neue Dokumentseiten werden auf Wunsch mit 200 statt 300 dpi gescannt; Farbe und JPEG-Qualität bleiben unverändert.
- Die Auflösung wird pro neuer Seite gespeichert. Ältere Seiten werden weiterhin als 300 dpi behandelt; PDF-Seitengröße und Texterkennung berücksichtigen die jeweilige Auflösung.
- Vorhandene gespeicherte PDFs bleiben unverändert.

# 0.1.2 — 5. Dezember 2026

- Eine gemeinsame Liste „Deine Dokumente“ unter dem Scan- und Benennungsbereich ersetzt die beiden bisherigen Übersichten.
- Gespeicherte PDFs und befüllte Entwürfe erscheinen gemeinsam, neueste zuerst, ohne zusätzliche Sechserbegrenzung.
- Fertige Scans werden während eines aktiven Auftrags früher angezeigt: Statusprüfung alle 0,7 statt 1,8 Sekunden.

# 0.1.1 — 4. Dezember 2026

- Letzte Scans stehen direkt oben in der Oberfläche, einschließlich noch nicht gespeicherter Entwürfe.
- Gespeicherte PDFs lassen sich dort direkt öffnen und herunterladen; Entwürfe gezielt weiterbearbeiten.
- Die Speicherbestätigung enthält einen direkten PDF-Link.
- Beim erneuten Öffnen wird ein Entwurf mit Seiten gegenüber einem leeren Entwurf bevorzugt.
- Das Erstellungsdatum stammt aus den bereits gespeicherten Auftragsdaten. Datenbankformat und PDF-Dateien bleiben erhalten.

# 0.1.0 — 3. Dezember 2026

- Private Scanoberfläche mit mehreren Seiten, bearbeitbaren Dateinamen, optionalem KI-Vorschlag und lokaler PDF-Ablage.
