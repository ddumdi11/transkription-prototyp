# Persönliche ASR-Anpassung

## Aktueller Stand

Die lokale faster-whisper-Engine unterstützt einen Kontext-Prompt und eine
separate Hotword-Liste. Der Kontext-Prompt bleibt der Standard. Hotwords sind
nach einem reproduzierbaren Vergleich mit massiven Textauslassungen bei einer
langen Aufnahme nur noch ein experimenteller Opt-in: Die automatische Pipeline
verwendet sie ausschließlich bei einem ausdrücklich gesetzten
`AUDIOREC_HOTWORDS`, und die GUI verlangt zusätzlich eine Aktivierung.

Prompt-Vokabular und sichere Ersetzungen stammen aus `project_glossary.json`.
Routingvarianten können dort demselben kanonischen Begriff und einem oder
mehreren Projekten zugeordnet werden. Hotword-Einträge bleiben für kontrollierte
Versuche erhalten, werden aber nicht mehr automatisch für Volltranskriptionen
übernommen.

Hotwords sind Hinweise für die Erkennung. Sie sind keine Textersetzungen und
belegen daher allein noch nicht, dass ein Wort falsch erkannt oder korrigiert
wurde.

### Decoder-Schalter: VAD und Kontext

Unabhängig von Prompt und Hotwords lassen sich zwei faster-whisper-Parameter
ausdrücklich setzen: `--vad`/`--no-vad` und
`--condition-on-previous-text`/`--no-condition-on-previous-text` (GUI: zwei
Checkboxen bei Engine „Lokal“). Ohne Angabe gelten die bewährten Defaults,
beide an; die automatische Pipeline setzt keine der Optionen.

- VAD aus kann Segmentgrenzen an langen Sprechpausen verbessern, die mit VAD
  teils über die Pause hinweg gezogen werden.
- Kontext aus kann Wiederholungsschleifen durchbrechen, kostet aber Kohärenz.
- Keine der Optionen ist eine allgemeine Qualitätsverbesserung für jede
  Aufnahme; sie dienen gezielten Vergleichs- und Wiederholungsläufen.
- Hotwords bleiben davon unabhängig und standardmäßig aus.

Die lokale Transkriptionsschnittstelle bewahrt inzwischen die von
faster-whisper gelieferten Segmenttexte und Zeitgrenzen. Mit
`--write-segments` entsteht neben dem Markdown eine Begleitdatei
`<Name>.segments.json`. Sie enthält stabile Segment-IDs, Start-/Endzeit, den
unbearbeiteten ASR-Text und separat den Text nach sicheren
Glossarersetzungen. Der eingebettete `transcript_sha256` bindet sie an genau
die gleichzeitig erzeugte Markdown-Fassung. Die automatische Inbox-Pipeline
aktiviert diese Ausgabe und trägt die eindeutige Drive-ID als `source_id` ein.
Sie akzeptiert einen Job nur mit vorhandener Segmentdatei als abgeschlossen.

## Segmentzeiten rein lesend prüfen

`analyze_segment_quality.py` sucht konservativ nach Segmenten, deren Textmenge
nicht zur angegebenen Dauer passt. Für jeden Treffer wird ein gepolstertes
Audiofenster standardmäßig acht Sekunden vor und nach dem Segment direkt über
FFmpeg in den Arbeitsspeicher gelesen. Der bereits mit Faster-Whisper
installierte Silero-Sprachdetektor bewertet getrennt:

- das Fenster vor dem nominellen Segment,
- das nominelle Segment selbst,
- das Fenster danach.

Damit lässt sich unterscheiden, ob rund um einen unmöglich kurzen Zeitstempel
weiterhin Sprache vorhanden ist, nur Geräusch erkannt wird oder das Umfeld
still ist. Sprache vor und nach einem zu kurzen Segment ist ein Hinweis auf
verrutschte beziehungsweise kollabierte Zeitgrenzen, aber noch kein Beweis für
fehlenden oder halluzinierten Text. Der Prüfer verändert grundsätzlich keine
Datei und führt keine automatische Korrektur durch.

```bash
.venv/bin/python -m pip install \
  -r requirements.txt -r requirements-local.txt

.venv/bin/python analyze_segment_quality.py \
  "staging/inbox/Aufnahme #1__DRIVE-ID.wav" \
  "staging/transcripts/Aufnahme #1__DRIVE-ID.segments.json"
```

Mit `--json` kann der Bericht später von einer Prüfansicht verarbeitet werden.
`--segment-id SEGMENT-ID` nimmt eine Stelle unabhängig von den automatischen
Schwellen auf; `--text-only` prüft ausschließlich die Segmentmetadaten und
benötigt die in `requirements-local.txt` aufgeführten Audio-Abhängigkeiten
NumPy und Faster-Whisper nicht.

### Begriffe und kontrollierte Prüfausschnitte

Ein **ASR-Segment** ist nicht nur der Text und auch nicht nur ein Stück Audio.
Es ist der vom Modell erzeugte Datensatz aus Segmenttext, Startzeit und Endzeit.
Der Bereich zwischen den beiden Zeiten heißt hier **nominelles Zeitintervall**.
Ein **Prüfausschnitt** ist dagegen ein bewusst größeres Audiofenster um dieses
Intervall. So kann ein korrekter Text auch dann akustisch gefunden werden, wenn
seine Zeitgrenzen kollabiert oder verschoben sind.

`review_segment_quality.py` plant für automatisch verdächtige oder explizit
ausgewählte Segmente standardmäßig zwölf Sekunden Kontext auf jeder Seite:

```bash
# Dry-Run
.venv/bin/python review_segment_quality.py AUDIO SEGMENTE

# Verlustfreien FLAC-Ausschnitt und Metadaten lokal erzeugen
.venv/bin/python review_segment_quality.py AUDIO SEGMENTE --confirm

# Zusätzlich mit Faster-Whisper neu transkribieren und vergleichen
.venv/bin/python review_segment_quality.py AUDIO SEGMENTE \
  --confirm --transcribe-local

# Mehrere Aufnahmen mit nur einer Modellladung prüfen
.venv/bin/python review_segment_quality.py \
  --input AUDIO_1 SEGMENTE_1 \
  --input AUDIO_2 SEGMENTE_2 \
  --confirm --transcribe-local

# Einen kollabierten Bereich kontrolliert bis zum nächsten Segment erweitern
.venv/bin/python review_segment_quality.py AUDIO SEGMENTE \
  --extend-to-next-segment --confirm --transcribe-local
```

Die Ausgaben liegen ausschließlich unter `staging/quality-review/`. Die
Neu-Transkription speichert ihre Modell-, Sprach-, Prompt- und
Hotword-Konfiguration reproduzierbar und ordnet ihre relativen Zeitangaben
wieder der Zeitachse der Quellaufnahme zu. Die errechnete Wortabdeckung ist
diagnostisch: Eine geringe Übereinstimmung löst eine menschliche Hörprüfung
aus, aber niemals eine automatische Textänderung.
Zeitangaben der Neu-Transkription, die selbst außerhalb des angeforderten
Prüffensters liegen, bleiben unverändert erhalten, werden aber mit
`timestamp_within_requested_window: false` und einem Warnungszähler markiert.

Der unabhängige Kontrolllauf lässt Prompt und Hotwords standardmäßig weg. Bei
kurzen Ausschnitten kann ein umfangreiches Glossar sonst selbst zum Inhalt der
Erkennung werden. `--use-pipeline-hints` ist deshalb eine ausdrückliche zweite
Messvariante und kein Default. Jede Konfiguration bekommt über ihren Hash eine
eigene Ergebnisdatei; kein vorhandener Vergleich wird überschrieben.

Bei stark kollabierten Endzeiten kann der gesuchte Text erst deutlich nach dem
nominellen Intervall liegen. `--extend-to-next-segment` nutzt dann die nächste
bekannte ASR-Grenze als kontrolliertes Fensterende. Eine Obergrenze von
standardmäßig 90 Sekunden ab dem nominellen Segmentstart verhindert
unbegrenzte Ausschnitte; sie ist mit `--max-extended-seconds` einstellbar.

## Längere Wiederholungen rein lesend melden

`eval/loop_check.py` erkennt unmittelbare Decoder-Schleifen. Bei langen
Aufnahmen tritt zusätzlich ein anderes Muster auf: Ein Satz oder Halbsatz
erscheint einige Dutzend Wörter später erneut, oft eingebettet in leicht
abweichenden Text. In einem kontrollierten Vergleich enthielt eine lokale
Transkription mehrere solcher Wiederholungen, die OpenAI-Gegenprobe dagegen
keine.

`analyze_repetitions.py` sucht dafür Wort-N-Gramme (Standard: 8 Wörter), die
ohne Überlappung schon früher vorkamen, fasst zusammenhängende Treffer zu einer
Fundstelle zusammen und meldet je Fundstelle:

- Länge der wiederholten Wortfolge,
- Abstand zum nächstliegenden früheren Vorkommen,
- Anzahl der Vorkommen im gesamten Text,
- bei einer `.segments.json` die Startzeiten beider Stellen (ASR-Rohtext).

```bash
.venv/bin/python analyze_repetitions.py \
  "staging/transcripts/Aufnahme #1__DRIVE-ID.segments.json" --json
```

Das Ergebnis ist ein Verdachtssignal, kein Fehlerurteil. Gesprochene
Wiederholungen sind möglich; auch ein bewusst konstruiertes Gegenbeispiel mit
einer absichtlich wiederholten Wortfolge wird daher gemeldet. Der Prüfer
entfernt deshalb nie Text, verändert keine Datei und endet auch mit Fundstellen
mit Exit-Code 0. Er ist nicht in die Inbox-Pipeline eingebunden.

## Bestätigte Textreparaturen planen

`quality_reviews.py` speichert menschliche Hörentscheidungen getrennt vom
kanonischen Transkript. `plan_transcript_repairs.py` fasst ausschließlich die
aktuellen bestätigten Entscheidungen aus der vorhandenen Datenbank zusammen:

Ein erst bei der Hörprüfung entdecktes Segment kann vor der Entscheidung
ausdrücklich registriert werden, auch wenn die automatische Textdichteprüfung
es nicht markiert hat:

```bash
.venv/bin/python quality_reviews.py \
  --register-manual SEGMENTE_JSON \
  --segment-id segment-000002
```

Diese Einzelregistrierung ist an den Transkripthash der Segmentdatei gebunden,
bleibt neben automatischen Kandidaten erhalten und verändert weder Transkript
noch Audio. Ein passender automatischer Kandidat wird dauerhaft als manuell
gewählt markiert; eine passende historische manuelle Entscheidung wird
reaktiviert. Abweichendes Segmentmaterial wird nicht wiederverwendet.

```bash
.venv/bin/python plan_transcript_repairs.py
.venv/bin/python plan_transcript_repairs.py --drive-id DRIVE_ID --json
```

Der Planer schreibt weder Schema noch Journalzustand und verändert keine
Transkriptdatei. Er unterscheidet reine Segmentgrenzfehler ohne nötige
Textänderung von bestätigten Wortfehlern, Auslassungen oder Halluzinationen.
Ist für einen Textfehler bereits eine ausdrückliche `REPLACE`-Kuratierung
vorhanden, lautet die Aktion `CURATED_REPLACEMENT_AVAILABLE`; ohne diese Aktion
bleibt sie ausdrücklich `CURATION_REQUIRED`, auch wenn die Hörentscheidung
bereits bestätigten Belegtext enthält. Dieser Beleg bleibt unverändert erhalten;
der segmentgenaue Ersatz wird separat gespeichert. Nachträgliche Kuratierung bleibt eine
eigene Operation: `quality_reviews.py --curate-replacement TEXT` speichert einen
bestätigten Ersatztext, während `--curate-delete` eine bestätigte Halluzination
ausdrücklich als `CURATED_DELETION_AVAILABLE` kennzeichnet. Beide Varianten
erfordern Drive-ID, Segment-ID und Kandidatenhash, sind bei identischer
Wiederholung idempotent und lehnen Konflikte oder abweichende
Transkriptversionen ab. Sie verändern weder Transkript noch Drive.

Eine später erkannte segmentübergreifende Überlappung wird nicht durch eine
falsche Lösch- oder Halluzinationsentscheidung kaschiert. Mit
`--revise-replacement TEXT --revision-note BEGRÜNDUNG` lässt sich der wirksame
Ersatz ausdrücklich neu zuschneiden. Der vorherige Stand bleibt zusammen mit
Transkripthash, Begründung und Revisionszeitpunkt in
`quality_review_curation_revisions` erhalten. `--revise-delete` unterliegt
weiterhin der Voraussetzung einer bestätigten Halluzination.

Schon bei der Kandidatenregistrierung wird
der SHA-256 des Quelltranskripts gebunden. Eine Entscheidung wird nur
angenommen, solange die gegenwärtige Datei noch genau dieser Version entspricht,
und speichert denselben Hash erneut. Der Planer vergleicht ihn später mit der
gegenwärtigen Datei (`MATCHED` oder `MISMATCH`). Ältere Entscheidungen ohne
gespeicherten Versionshash bleiben sichtbar, werden aber als `UNVERIFIED`
ausgewiesen. Nur `MATCHED` ist für eine spätere Reparatur versionssicher
freigegeben.

Schema 3 ergänzt den deterministischen `plan_sha256` und die zur späteren
Kandidatenprüfung benötigte Textdichte. Ein eingefrorener Plan kann mit
`build_transcript_previews.py --check` vollständig schreibfrei geprüft werden.
Der erwartete Plan-Hash muss ausdrücklich mitgegeben werden; außerdem wird der
Plan aus der Datenbank neu aufgebaut. Enthält er auch nur einen HOLD-Fall
(`CURATION_REQUIRED`, `MISMATCH` oder `UNVERIFIED`), bleibt der gesamte Lauf
gesperrt. Die Prüfung bindet außerdem die gegenwärtigen Transkriptbytes, die
Segmentdatei, den Kandidatenhash und die vollständige Rekonstruktion des
Textkörpers ein. Ohne `--check` erzeugt das Werkzeug standardmäßig unter
`staging/repair-previews/<plan_sha256[:16]>/` eine nichtkanonische
Vorschaufassung, einen verständlichen Diff und JSON-Manifeste. `--output-dir`
wählt ein anderes, weiterhin gegen geschützte Betriebsorte geprüftes Ziel;
auch dort entsteht dasselbe Unterverzeichnis aus dem Plan-Hash. Kanonisches
Transkript, Segmentdatei, Datenbank und Drive werden nicht verändert. Ein
identischer Wiederholungslauf schreibt nichts erneut; abweichende vorhandene
Ausgaben werden abgelehnt.

Für bestätigte Entscheidungen aus der Zeit vor dieser Hash-Bindung prüft
`bind_legacy_quality_reviews.py` im Standardlauf rein lesend eine konservative
Beweiskette: aktueller und veröffentlichter Transkripthash, zeitliche Reihenfolge
von Veröffentlichung, Dateien und Entscheidung sowie der unveränderte
Detektorkandidat müssen zusammenpassen. Eine bestätigte Ausführung ist
absichtlich unteilbar: Enthält der unveränderte Plan auch nur einen
`HOLD`-Eintrag, endet der gesamte Lauf vor der ersten Bindung; auch alle
`ELIGIBLE`-Einträge bleiben dann unverändert. Nur ein Plan ohne `HOLD` kann mit
dem angezeigten Plan-SHA-256 ausdrücklich und atomar gebunden werden. Dabei
werden weder Transkript noch Segmentdatei oder Drive verändert.

Der gestufte [Lernplan für lokale KI und den digitalen
Check](LERNPLAN_LOKALE_KI_UND_DIGITALER_CHECK.md) verwendet dieselben
kanonischen Fachbegriffe als dauerhafte Referenz für Erklärungen und
Kundengespräche. Sein Zeitplan dokumentiert die Vorbereitung im September
2026 und ist nicht mehr aktuell.

## Nächster Ausbauschritt: Korrekturbeispiele sammeln

Für eine spätere persönliche Modellanpassung soll die App bestätigte
Korrekturen zusammen mit dem zugehörigen Audiosegment erfassen. Ein Beispiel
besteht mindestens aus:

- Quell-Drive-ID und Audiodatei,
- Start- und Endzeit des Segments,
- unbearbeitetem ASR-Text,
- bestätigtem Korrekturtext,
- betroffenem Begriff und Erstellungszeitpunkt.

Die technische Grundlage aus Segmenttext und Zeitstempeln ist damit vorhanden.
`create_correction_sample.py` plant zunächst ohne Schreibzugriff, welches
Segment zu einem bestätigten Begriff gehört. Nur ein ausdrückliches `--confirm`
schneidet diesen Zeitbereich per FFmpeg ohne Neukodierung aus und schreibt eine
Trainings-Metadatendatei mit Drive-ID, Rohtext, normalisiertem Text,
bestätigtem Korrekturtext und SHA256. Mehrdeutige Treffer müssen durch eine
Segment-ID aufgelöst werden. Reine Hotword-Treffer werden nicht automatisch als
Trainingsbeispiele behandelt.

Die Beispiele bleiben zunächst lokal unter `staging/training-samples/`. Eine
Prüfansicht in der GUI und ein kontrollierter Drive-Upload sind spätere
Ausbauschritte.

Vorgesehene Drive-Struktur:

```text
AudioRec/
├── Recordings/
├── Transcripts/
├── Training Samples/
└── Project Copies/
```

Vor einem Umzug wird der kanonische Aufnahmeordner anhand seiner Drive-ID
bestimmt. Die Aufnahme-App muss nach dem Umzug mit je einem automatischen und
manuellen Testupload geprüft werden. Gleichnamige Ordner werden bis dahin nicht
gelöscht.
