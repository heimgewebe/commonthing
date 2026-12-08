---
id: deploy.production-hold-first-start
title: "Production HOLD: autorisierter erster Reconciler-Start"
doc_type: runbook
status: active
summary: "Nachweisgrenzen und Freigabeablauf für den ersten produktiven Reconciler-Start; keine eigenständige Produktionsfreigabe."
relations:
  - type: relates_to
    target: docs/deploy/merge-to-live.md
  - type: relates_to
    target: scripts/ops/verify_production_hold_release.py
---

# Production HOLD: ausdrücklich autorisierter erster Reconciler-Start

Status: technischer Root-Freigabevertrag, **keine** automatische Produktionsfreigabe.
Vor dem ersten Start müssen ein echter Restic-Restore, der verschlüsselte
Off-Host-PostgreSQL-Restore und die exakte Main-/OCI-Identität nachgewiesen sein.
Privacy-, Alarm- und Empfangsprozesse werden separat betrieben; sie sind keine
zusätzlichen Hash-Pflichtfelder für den technischen Produktionsstart.

## Recovery-Adoption unter HOLD

Der Installer kann den Verifier aus einem exakt geprüften aktuellen Main
separat bereitstellen, ohne HOLD zu verändern:
`scripts/ops/install-production-reconciler.sh --recovery-import-only --commit <Main-SHA>`.
Der Modus ist mit `--preflight-only` und `--defer-reconcile` unvereinbar.
Er installiert ausschließlich
`/usr/local/libexec/weltgewebe-recovery-import-verifier` und meldet seinen
Digest sowie `release_authorized=false`.

Der vorhandene autorisierte Produktions-Root-Operator übernimmt ausschließlich
den vom echten Recovery-Lauf erzeugten nativen Bundle über den vorhandenen
administrativen SSH-Pfad:
`/usr/bin/python3 -I -B /usr/local/libexec/weltgewebe-recovery-import-verifier --adopt-external-recovery`
(begrenzt stdin, root-only). Keine zusätzliche Schlüsselidentität, kein
Signer-Pin, keine neue sudo-/SSH-Freigabe. Die Backup-Leseidentität
`ctbackup` darf diesen Aufruf nicht erhalten; die frühere separate
Importdelegation ist nicht Teil dieses Vertrags.

Die Adoption vertraut der bereits autorisierten Root-Rolle und prüft die
vollständige native Restore-Evidenz. Sie ist keine unabhängige kryptografische
Authentisierung des Produzenten und keine Freigabe. HOLD, Releaseentscheidung,
Timer und aktive Deployment-Software bleiben unverändert.

## Root-gebundene Releaseentscheidung

Ein autorisierter Root-Operator erstellt nach Prüfung der **tatsächlich
ausgeführten Wiederherstellungen** die Datei
`/etc/weltgewebe/production-hold-release.json`. Die Datei gehört
root, ist kein Symlink/Hardlink und besitzt Modus `0600`. Weder dieses
Repository noch der Installer erzeugen oder überschreiben sie.

Verbindliches Schema (Werte sind **keine** Produktionsbelege, sondern
schematische Platzhalter):

```json
{
  "schema_version": 1,
  "kind": "weltgewebe.production-hold-release.v1",
  "environment": "production",
  "decision": "release",
  "commit": "<40-stelliger freigegebener Commonthing-Main-SHA>",
  "schaubild_image_digest": "sha256:<64-stelliger akzeptierter OCI-Digest>",
  "offhost_age_recovery_sha256": "<SHA-256 des echten externen Entschlüsselungs- und PostgreSQL-Restore-Receipts>",
  "restic_authority_sha256": "<SHA-256 eines unabhängigen Restic-Authority-Receipts>",
  "authorized_by": "<autorisierte Person oder Rolle>",
  "approved_at": "<ISO-8601-Zeitpunkt mit Zeitzone>"
}
```

Die beiden Hashfelder sind **Referenzen auf echte Wiederherstellungsbelege**.
Der Validator prüft Format, root-geschützten Speicherort, Identität von Main
und OCI sowie die Entscheidung; die Belege muss der Operator tatsächlich lesen.
Ein syntaktisch gültiger Datensatz ersetzt keinen realen age-Off-Host-Restore.
Die bisherigen Felder `privacy_acceptance_sha256`,
`alarm_delivery_sha256` und `human_acknowledgement_sha256`
werden aus Kompatibilitätsgründen weiterhin akzeptiert und bei Angabe
validiert, sind aber für neue Releases **nicht nötig**. Ein privater age-Key
auf dem getrennten Wiederherstellungsrechner genügt; ein dritter Offline-Rechner
ist keine Release-Bedingung.

Standardmäßig gilt die Freigabe ausschließlich für den angegebenen Main-Commit
und Schaubild-OCI-Digest. Nach erfolgreichem Erststart kann der zuständige
Root-Operator zusätzlich `"routine_web_releases": true` setzen. Dies ist eine
ausdrückliche Dauerentscheidung für kleine UI-Folgereleases, keine allgemeine
Produktionsfreigabe. Sie setzt tatsächlich gelesene Off-Host- und Restic-
Recovery-Belege voraus.

Der bestehende Reconciler prüft einen neuen Zielcommit unter seinem
Produktionslock: Nachfolger des freigegebenen Commits (und der letzten
Routinezulassung), ausschließlich reguläre Dateien unter `apps/web/src/`,
`apps/web/tests/` oder die bestehende Performance-Policy (ausgenommen
Authentifizierungs- und Service-Worker-Einstiegspfade), unveränderter
Schaubild-OCI-Digest, erfolgreiche exakte Main-Push-CI einschließlich des
Required-Merge-Gate-Jobs im jüngsten Attempt sowie tatsächlich adoptierte
native externe Recovery (36 Stunden für Backup und Pull, 48 Stunden für
Restore-Evidenz) und lokale Backup- und Restore-Belege (26 beziehungsweise
192 Stunden).
GitHub-Störung, fehlende CI, Scope- oder Recovery-Abweichung lassen den alten
Stand aktiv; besondere Releases benötigen weiterhin eine exakte Entscheidung.

Für reguläre Schaubild-Folgereleases kann der Root-Operator zusätzlich
`"routine_schaubild_releases": true` in derselben Freigabe setzen. Die bisherige
UI-Freigabe allein erlaubt weiterhin keinen anderen OCI-Digest. Der neue
Opt-in erlaubt innerhalb des bestehenden UI-Scopes zusätzlich die reguläre
Änderung des unveränderlichen Renderer-Locks; Backend-, Migrations-, CI-,
Runtime- und Autoritätsänderungen bleiben ausgeschlossen. Bei geändertem
Digest muss der exakte Producer-Lauf samt Build-/Publish-Jobs und die
Registry-Identität erfolgreich verifiziert sein. Das V3-Routine-Receipt
bindet diese Evidenz und den tatsächlichen Ziel-Digest an denselben Root-Grant;
der Grant selbst bleibt unverändert. V2 bleibt für den unveränderten
Renderer gültig. Entzug oder Änderung des Grants invalidiert beide.
Der Opt-in ist eine einmalige Operatorentscheidung, keine erneute Freigabe
pro Renderer-Release; seine produktive Adoption steht aus.

Nach produktiver Installation des exakten Image-Wechsel-Verfahrens kann der
Root-Operator in derselben Freigabe zusätzlich `"routine_backend_releases": true`
setzen. Das initiale Routinefenster ist bewusst begrenzt auf die durch den
bestehenden Kreis-/Sitzungsnachweis abgedeckten Routen
`circles.rs`, `personal_events.rs` sowie die Gesundheits-/Metadatenrouten,
Backend-Tests und begleitende Markdown-Dokumentation. Änderungen an Worker,
gemeinsamem Persistenzcode, Authentifizierung, Migrationen, Abhängigkeiten,
externen Zustellungen oder Produktions-/CI-Autorität bleiben Ausnahmefälle.
Auch Änderungen an `policies/performance.v1.json` sind bei aktivierter
Backend-Freigabe Ausnahmefälle: Die Datei wird in das API-Image kopiert und
ist daher keine reine UI-Änderung. Die bisherige Web-Freigabe ohne
Backend-Opt-in bleibt unverändert.
Die Prüfung ist kein umfassender Beweis beliebiger Seiteneffekte; bei einer
fachlich nicht abgedeckten Änderung ist eine ausdrückliche Ausnahme erforderlich.

Die bestehende Routinezulassung erlaubt zunächst nur die Vorbereitung.
Unter der nativen Deployment-Sperre prüft der Reconciler zusätzlich den
tatsächlich öffentlich verifizierten vorherigen Stand und dessen exaktes
Rückrollarchiv. Der Vergleich erfolgt sowohl gegen die Root-Freigabe als auch
gegen diesen tatsächlich aktiven Vorgänger, damit Backend-Reverts nicht als
Frontend-Änderung fehlklassifiziert werden. Bei einem Backend-Delta muss der
bereits installierte Kompatibilitätsprüfer das konkrete alte/neue Image-Paar
erfolgreich geprüft haben. Ohne Nachweis oder bei abweichendem Image
unterbleibt der Anwendungswechsel; der direkte Deploy-Helfer prüft dieselbe
Bedingung unter der geerbten Reconciler-Sperre und akzeptiert keinen
ungeprüften Build-Fallback. Gleichzeitige Backend- und Renderer-Änderungen
benötigen getrennte Routineauslieferungen. Nachfolgende reine UI- oder
Renderer-Änderungen benötigen bei nachgewiesen unverändertem Backend-Quellstand
keine zusätzliche Backend-Prüfung. Bei fehlender gesunder Baseline ist
unter diesem Opt-in eine ausdrückliche Recovery-/Ausnahmefreigabe erforderlich.
Die Freigabe darf erst nach Installation des zugehörigen Verifiers gesetzt
werden; die tatsächliche automatische Auslieferung bleibt separat nachzuweisen.

Die automatisch erzeugte, root-eigene Datei
`/etc/weltgewebe/production-routine-release.json` bindet genau einen Zielcommit
und den exakten CI-Lauf, Attempt und Gate-Job sowie die Hashes des adoptierten
Recovery-Bundles und der gelesenen lokalen Manifest-/Restore-Belege an die
unveränderte Operatorentscheidung. V1-Receipts bleiben historische
Abstammungsevidenz, autorisieren aber nach Adoption des neuen Verifiers
keine erneute Bereitstellung. Alle bestehenden
Deploy-Helfer prüfen den Zielcommit weiterhin exakt. Der Reconciler ändert
niemals die Operatorentscheidung selbst. Eine Änderung, Rücknahme oder das
Entfernen der Root-Freigabe entwertet die abgeleitete Zulassung sofort bei
der nächsten Prüfung. Für einen ausdrücklichen HOLD die Root-Freigabe entziehen
und den Timer deaktivieren; bereits laufende Deployments benötigen weiterhin
sicheres Betriebshandling. Vor einem Rollback die gewünschte exakte Version
und die Recovery-Belege prüfen. Unabhängige Off-Host-Wiederherstellung und
Restic werden weiterhin separat nachgewiesen und überwacht; der lokale
Restore-Proof ersetzt sie nicht.

## Recovery-Frische und Alarmierung im Betrieb

Die früheren Prüfverträge nennen **26 Stunden** für den lokalen Backup-Nachweis,
**36 Stunden** für den verschlüsselten Off-Host-Pull und **192 Stunden** für
einen lokalen Restore-Proof. Diese Intervalle messen unterschiedliche Aussagen
und sind **kein** vereinbartes gemeinsames Recovery Point Objective (RPO).
Die für die Produktionsfreigabe zulässige maximale Datenverlustspanne und
das Alter der echten extern restaurierten Kopie müssen anhand eines separaten
fachlichen Recovery-Receipts entschieden werden. Ein lokaler 192-Stunden-Test
ersetzt niemals die isolierte Entschlüsselung einer externen age-Kopie.

Ein unabhängiger Watcher soll Versionsdrift, Backupfehler und Störungen
erkennen. Alarmzustellung und tatsächliche Kenntnisnahme müssen als eigene
Betriebsaussagen dokumentiert werden, dürfen aber den technischen Reconcile
nach bestandenem Recovery nicht künstlich blockieren. Der Watcher darf nicht
behaupten, dass ein Mensch eine Nachricht gelesen hat.

## Aktivierung und Readback

- `activate-production-reconciler-from-release.sh` validiert Releasepfad,
  root-gebundene Freigabe und den **read-only** Installer-Preflight, bevor
  `ensure_web_push_vapid_env.py` einen privaten VAPID-Key erzeugen könnte.
- Der Installer validiert die Freigabe erneut und vergleicht den Commit zuerst
  gegen `ls-remote origin main`. Ein inaktiver Timer sperrt `--defer-reconcile`
  vor jeder VAPID-Mutation. In der expliziten erstmaligen Startvariante
  deaktiviert er einen vorhandenen Timer vor Systemd-Installation, startet
  danach **zuerst** den Service und aktiviert den Timer erst nach dessen Erfolg.
- Der Timer verwendet `OnActiveSec=2min` statt `OnBootSec=45s`, somit keine
  rückwirkend fällige Boot-Auslösung beim Enable. Vor jeder gemeinsam genutzten
  State-, Lock-, Git-Tracking-Ref-, Timer-, VAPID- oder Release-Wirkung prüfen
  Installer, Aktivator, Reconciler und direkter Deploy-Helfer **beide**
  Root-HOLD-Identitäten: den exakten Main-Commit und den OCI-Digest aus dem
  unveränderlichen Git-Objekt `<commit>:infra/schauwerk-editor/release-lock.json`.
  Ist der genehmigte Commit noch nicht lokal vorhanden, darf ausschließlich
  dessen Objektinhalt mit `--no-write-fetch-head` und ohne Tracking-Ref-Ziel
  aus dem Git-Remote geholt werden. Dies verändert den lokalen Git-Objektspeicher,
  aber weder FETCH_HEAD noch Branch-/Remote-Refs; es ist kein Deploymentbeweis
  und keine Freigabe für weitere Nebenwirkungen. Der Reconciler validiert beide
  Identitäten erneut nach dem regulären lockgebundenen Fetch, vor Build-Cache-
  sowie vor Deployment- und Migrationsänderungen.
- Ein erfolgreicher Installer, manueller Service-Run oder aktivierter Timer
  **beweist noch kein Produktions-PASS**. Erforderlich sind ein terminaler
  Reconcile-Receipt, tatsächliche Docker-OCI-Identität, Frontend/API-Identität,
  nativer Renderer-Browserreadback sowie unabhängige Watcher-Konvergenz.

**Verboten:** Die bestehende HOLD-Sperre durch `systemctl enable --now`,
direktes `docker compose up`, alte Klartext-Pulls oder eine synthetische
Offline-Identity zu umgehen.

## P0-Zielvertrag (Entwurf, noch nicht aktiviert)

Der vorstehende v1-Vertrag beschreibt den gegenwärtig installierten Freigabepfad.
Die strukturelle Reparatur vom 30. November 2026 ersetzt nicht den Reconciler,
sondern dessen versionsgebundene Dauerfreigabe. Bis zur nachgewiesenen
Aktivierung bleibt v1 unverändert wirksam.

### Dauerentscheidung und exact admission

- Die bestehende root-geschützte Entscheidung wird versionskompatibel um eine
  ausdrückliche dauerhafte Produktionspolicy erweitert. Einmalige kontrollierte
  Adoption des neuen Verifiers; kein erneuter Root-CAS für normale Nachfolger.
  HOLD, Widerruf, fehlende oder beschädigte Policy sperren weiterhin jede neue
  Deploymentwirkung. Kein Installer und kein Kandidatencommit erteilt sich
  selbst die Produktionsbefugnis.
- Der installierte, vertrauensgebundene Validator prüft unter dem vorhandenen
  Produktionslock den exakten aktuellen Main, vollständige erforderliche
  CI-Evidenz, Git-/OCI-Identität inklusive Renderer-Wechsel, Recovery-Frische
  und Änderungsrisiko. Er bindet das Ergebnis atomar an Zielcommit, OCI-Digests,
  Policy-Version und die tatsächlich geprüften Recovery-Evidenzen. Kein
  caller-gelieferter PASS und keine ungeprüften Hashfelder. Die vorhandenen
  Eintrittspunkte (Reconciler, Installer, Aktivator, direkter Deploy-Helfer)
  bleiben dieselbe Autoritätsgrenze; ein ausdrückliches HOLD entwertet die
  abgeleitete Zulassung vor jeder weiteren Wirkung.
- Normale Frontend- und Backendänderungen, gewöhnliche Build-/Dependency-
  Änderungen und verifizierte immutable Images sind der normale Zulassungsfall.
  Nicht pauschal jede API-Datei oder jeden OCI-Wechsel als Ausnahme behandeln.
  Unbekannte bzw. außergewöhnliche, schwer rückgängig zu machende Änderungen
  (insbesondere destruktive Datenmigration, nicht rückwärtskompatible
  Persistenzänderung und Erweiterung der Produktionsautorität) separat
  entscheiden. CI- und Policy-Änderungen dürfen nicht die Prüfung ihrer
  eigenen Freigabe abschwächen. Keine bloße Pfadliste als Beweis semantischer
  Rückrollbarkeit. Risikoevidenz und tatsächlicher Diff vom zuletzt erfolgreich
  ausgelieferten Stand sind maßgeblich; ein nur zugelassener, aber fehlgeschlagener
  Stand ist keine neue Last-known-good-Baseline.

### Externe Recovery als wiederkehrender, tatsächlich ausgeführter Nachweis

- Die bestehenden Off-host-Pull- und Restic-Dienste auf dem Heim-PC nutzen;
  keine zweite Backupinfrastruktur. Aus der jüngsten geeigneten Restic-Sicherung
  die exakte verschlüsselte Kopie und zugehörigen Manifeste in ein isoliertes
  temporäres Verzeichnis restaurieren, entschlüsseln, Prüfsummen abgleichen und
  die restaurierten Bytes wirklich in einem Netzwerk-none-PostgreSQL-Container
  importieren. Erforderliche Tabellen und Wiederherstellungsergebnis prüfen,
  Container und temporären Klartext entfernen. Ein kombinierter Restore kann
  beide bisherigen Recovery-Aussagen beweisen; ein bloßer Pull, gzip-Test
  oder lokaler Produktions-Restore nicht.
- Aktuellen Off-host-Pull und Alter der restaurierten Daten separat beobachten.
  Vorgeschlagene Anfangswerte: täglicher echter Restore, maximal 36 Stunden
  Alter des jüngsten Off-host-Pulls/Backups und 48 Stunden für restaurierte
  Snapshotdaten sowie den echten externen Restore. Diese Werte sind eine
  Betriebsentscheidung, vor Aktivierung anhand realer Backupzeitfenster zu
  prüfen; die bestehenden lokalen 26/192-Stunden-Prüfungen nicht als Ersatz
  verwenden. Keine Abhängigkeit vom jederzeit eingeschalteten Heim-PC.
- Nur nichtgeheime, maschinenlesbare, quellgebundene Nachweise über einen
  vorhandenen administrativen SSH-Transport zur bereits autorisierten
  Produktions-Root-Rolle übermitteln. Diese übernimmt das tatsächliche
  Ergebnis; der Validator prüft Inhalt, Integrität, Zeitstempel und Bindung
  an die restaurierten Artefakte. Kein privater age-/Restic-Schlüssel auf
  commonserver, keine neue Root-Schreibbefugnis oder Signieridentität. Secret-Zugang
  ausschließlich über den dafür autorisierten technischen Pfad; der aktuelle
  task_start-Secret-Guard wird nicht durch umformulierte Befehle umgangen.

### Rollout und Abnahme

- Vor Änderungen letzten tatsächlich gesunden Release samt benötigten
  Artefakten und Rückfallpfad sichern. Nur rückwärtskompatible Migrationen
  automatisch zulassen, wenn die vorherige Version weiterhin funktioniert.
  Nach fehlgeschlagener Live-Verifikation kontrolliert zum letzten gesunden
  kompatiblen Stand zurückkehren; kein automatischer destruktiver DB-Restore.
  Die vorhandenen Marker für den aktuellen, vorherigen und zuletzt vom
  Reconciler geprüften Release schützen deren Frontend-Artefakte und
  Release-Verzeichnisse vor Alters- und Mengenbereinigung. Ungültige Marker
  stoppen die Bereinigung; sie stellen keine Rückfallfreigabe dar.
  Root-HOLD und Deploymentlock bleiben respektiert.
  Der erste ausführbare Rückfallpfad ist enger als das langfristige Ziel:
  Nur unveränderte API-, Cargo-, Konfigurations-, Vertrags-, Policy-,
  Backend-Build-/Startskript- und Compose-Eingaben sind automatisch
  rückfallberechtigt. Die einzige eng begrenzte Compose-Ausnahme ist die
  additive dedizierte schreibgeschützte Forgejo-Frontdoor-Einbindung: Das
  native normalisierte Compose-Modell muss ansonsten vollständig identisch
  bleiben. Gleichbleibende Migrationen allein reichen nicht.
  Ausnahme-Releases behalten ihre verifizierten Webartefakte, aber erhalten
  ohne echten Kompatibilitätsnachweis keine automatische Rückfallzusage.
  Alte verifizierte direkte Schema-4-Receipts werden für die Archivprüfung
  im Speicher validiert, nicht umgeschrieben. Eine fehlgeschlagene öffentliche
  Prüfung des alten Releases entzieht die automatische Rückfallzusage, sperrt
  aber keinen ansonsten autorisierten korrigierenden Nachfolger. Auch
  fehlende historische Helper-Receipts oder nicht mehr vorhandene Archive
  entziehen lediglich die Rückfallzusage; bei Reparatur derselben Version
  ohne erhaltenes Archiv wird der exakt autorisierte Quellstand neu gebaut.
  Ein veränderter vorheriger Worktree, fehlende Vorfahrenbeziehung oder
  abweichende laufende Image-Referenz liefert keine automatische Runtime-
  Rückfallzusage. Unsichere Quellen, fehlerhafte Receipt-Identitäten oder
  vorhandene beschädigte Archive bleiben Fehler. Ein belegter Konflikt
  am bestehenden Compose-Lock bleibt ein temporäres Hindernis.
  Die vollständige versionsübergreifende Backend-Prüfung bleibt ausstehend.

  Bleibt ein früherer Deploy-Aufruf ohne automatisch auflösbaren Rückfall
  offen, kann der bereits autorisierte Produktions-Root-Operator den
  vorhandenen direkten Deploy-Helfer mit `--recover-pending` aufrufen.
  Zuvor den tatsächlichen Runtime-/Datenzustand prüfen und erforderliche
  unabhängige Recovery durchführen. Der bestehende Aufruf mit exaktem
  aktuell freigegebenem Main, geprüftem Webarchiv und SHA-256 bleibt
  unverändert; die Option wählt unter dem Produktionslock genau einen
  offenen Aufruf oder den ausdrücklich freigegebenen, zuvor zurückgerollten
  Zielcommit. Eine abgeleitete Routinefreigabe genügt nicht. Vor Migration
  und Anwendungsänderung bindet dasselbe Receipt den manuellen Recovery-
  Versuch als `direct_recovery_pending`, unter Erhalt der ursprünglichen
  Aufrufidentität und der Rückfallbasis. Ein Prozessabbruch, Fehler oder
  Main-Wechsel lässt diese explizite Recovery offen; der Timer darf
  insbesondere keinen alten, möglicherweise inkompatiblen Rollback
  ausführen. Nach Zustandsprüfung kann der Root-Operator die direkte
  Recovery mit dem aktuell exakt freigegebenen Ziel fortsetzen.
  Erst nach erfolgreichem direktem Deploy-Readback und erneuter Prüfung
  der Root-Freigabe wird derselbe Nachweis als
  `settled_by_direct_recovery` mit der Identität des Recovery-Receipts
  abgeschlossen. Kein automatischer DB-Restore, keine neue Freigabedatei,
  keine Freigabe durch den Kandidaten selbst. Der vollständige öffentliche
  Produktionsreadback bleibt anschließend erforderlich.
- Bestehende State-/Receipt-Ausgabe und unabhängigen Produktionswatcher nutzen:
  konkrete blockierende Bedingung, Zielidentity und Reparaturauftrag statt
  neuer Scheduler-/Queue-Wahrheit. Bureau-Intake-Reparatur
  BUREAU-CONTROL-PLANE-V3-FU-INTAKE-AUTHORITY-CONVERGENCE-20261126 nicht
  duplizieren; Candidate-Aufnahme ist keine Task-Publikation.
- Regressionen: normales Backend und verifizierter OCI-Wechsel passieren;
  falscher Head, fehlende/fehlgeschlagene Required-CI, falsche Imageidentität,
  stale/missing/manipulierte Recovery-Belege, expliziter HOLD, Widerruf zwischen
  Admission und Effect, nicht rückrollbare Migration, Main-Advance und
  Fehler beim Live-Smoke werden kontrolliert behandelt. Für den Rückfallpfad
  realen isolierten Fehlerfall mit altem funktionsfähigem Stand prüfen.
- Produktivabnahme: Ausgangsstand Main 86a65876, CI 46306468346 erfolgreich,
  API live 82ea0628, Reconciler Exit 76. Die Zielrevision zum Zeitpunkt der
  Auslieferung erneut aus Main bestimmen; keinen bereits überholten SHA
  erzwingen. Neuer Reconciler muss installiert und auf aktiver Version
  nachgewiesen sein; reguläre automatische Admission und Rollout ohne
  erneuten manuellen Root-CAS beobachten. Web/API, tatsächliche OCI-Identität,
  öffentlicher nativer Schaubild-Renderer im Browser, unabhängiger Watcher
  und terminale Receipts müssen konvergieren. Eine zweite normale
  Nachfolgeauslieferung ohne Policyänderung beweist Dauerbefugnis.
  Keine Merge-/CI-/Health-Gleichsetzung mit Produktivabnahme.

Ist-Stand 30.11.2026: Bureau-Kandidat 21947, Implementierungslane
c851a3ba0fb98bb12ae014c0c47d1ff2. Frischer echter Off-host-PostgreSQL-Restore
(Task 982db6aa70d54590b588a5c5) PASS; separater Restic-Zugang derzeit durch
Secret-Guard vor Ausführung blockiert. Dieser Abschnitt ist ein
Implementierungsentwurf, keine bereits aktive Produktionspolicy.

### Umgesetzte Recovery-Validierung (Kandidat, nicht produktiv aktiviert)

Der bestehende Python-Verifier besitzt jetzt eine reine Prüfung der tatsächlichen
Original-Receipts. Keine vorhandene HOLD- oder Routinezulassung verwendet sie
bereits als neue Autorität.

- Die fünf bereits verwendeten Belegtypen (age- und Klartext-Manifest, Pull-
  Receipt, tatsächlicher PostgreSQL-Restore und Restic-Restore-Authority)
  werden als Originalbytes miteinander verbunden. Snapshot, Artefaktpfade,
  Größen, SHA-256, Containeridentität, Tabellennachweis, Zeitordnung und
  tatsächliches Restore-Ergebnis müssen zusammenpassen. Verschiedene
  Backups werden nicht zu einem scheinbar erfolgreichen Restore kombiniert.
- Der isolierte PostgreSQL-Import und der tatsächliche Restic-Restore dürfen
  getrennt ausgeführt werden, sofern nachgewiesen dieselben verschlüsselten
  und entschlüsselten Bytes vorliegen. Das vermeidet einen zweiten Import
  ohne Informationsgewinn. Der Restic-gzip-Test allein reicht nicht.
- Die root-geschützte, atomar importierbare Datei
  `/etc/weltgewebe/production-external-recovery.json` enthält nach der
  autorisierten Adoption den vorhandenen nativen Bundle als unveränderten
  JSON-Text in `bundle` mit `schema_version: 1` und
  `kind: commonthing.operator-adopted-recovery.v1`. Der Bundle selbst enthält
  `kind: commonthing.external-recovery-evidence.v1` und die fünf Textfelder
  `age_manifest`, `plaintext_manifest`, `pull_receipt`, `postgres_receipt`,
  `restic_receipt` mit unveränderten UTF-8-Originalrecords. Der Reader
  verwendet die vorhandene sichere Eigentümer-/Dateiprüfung, akzeptiert
  keine externen Pfad-, UID- oder Uhr-Overrides und beschränkt die Größe.
  Kein vom Client behaupteter Freigabestatus wird akzeptiert.
- Der read-only CLI-Modus `--check-external-recovery` liefert bei gültiger
  Evidenz JSON mit den abgeleiteten Digests und `release_authorized: false`.
  Er schreibt weder das HOLD noch eine Routinezulassung. Die maximale
  Nachweis-/Datenfrische von 48 Stunden ist hier zunächst nur im
  Kandidatenvertrag enthalten; der jüngste laufende Off-host-Pull
  (36 Stunden) bleibt separat zu prüfen.
- Die Root-Adoption ersetzt keine echte Recovery-Ausführung und behauptet
  keine kryptografische Produzentenidentität. Der bestehende autorisierte
  Operator übernimmt ausschließlich das Ergebnis des tatsächlich ausgeführten
  nativen Restore. Alte rohe Diagnosebundles bleiben Diagnose. Der vorhandene
  private age-Schlüssel bleibt auf dem Recovery-Host. Kein Secret-Guard-Bypass.

Bureau-Aufgabe `WELTGEWEBE-OS-V1-FU-COMMONTHING-PRODUCTION-ADMISSION-20261130`
wurde regulär mit serverseitiger Authority publiziert (Revision 1, ready,
Receipt 7dfa6eb3). Implementierungslane weiterhin c851a3ba0fb98bb12ae014c0c47d1ff2.
Der aktuelle Produktionsstand wurde noch nicht geändert. Die bestehenden
Bureau-Übergangs- und Recovery-Produzentenaufgaben bleiben offen.

### Native Restic-Artefakte statt zusätzlicher privilegierter Ausführung

Der vorhandene `heim-pc-restic-recovery-probe.service` in
`heimgewebe/heim-pc` besitzt bereits die feste Rootbroker-Grenze und prüft
Mount, Repository-ID, Snapshot und erfolgreiche Systemd-Backup-Invocation.
Die Erweiterung ist als
`HEIM-PC-NIXOS-MIGRATION-V1-FU-COMMONTHING-RESTIC-ARTIFACT-PROOF-20261130`
(Revision 1, ready, Bureau Event 22023) separat registriert, weil dieses
Repository einer anderen Arbeitsreservierung unterliegt.

Kein zweiter Repository-Integritätscheck, keine neue frei parametrierbare
Root-Restic-CLI und keine age-Privatschlüsselübertragung. Der vorhandene
Root-Probe stellt den ciphertext und die drei kleinen Metadatenartefakte
in einem privaten temporären Ziel tatsächlich wieder her. Sein bisheriger
Host-Proof bleibt unverändert. Der getrennte Commonthing-Root-Nachweis
enthält ausschließlich folgende Felder:

- `schema_version: 2`, `kind: commonthing.restic-artifact-restore.v2`,
  `result: pass`, `host: heim-pc`, `root_execution: true`;
- `repository: /var/lib/heim-pc-backup/restic/heim-pc`,
  `repository_id`, `backup_uuid`, `snapshot_host: heim-pc-nixos`,
  `snapshot_tag: nixos-seagate`, `backup_invocation_id` (32 Hexzeichen);
  IDs werden aus der bestehenden fest gebundenen Root-Probe übernommen;
- `snapshot_id` (vollständige 64 Hexzeichen), `snapshot_created_at` und
  `observed_at` (Zeitzone), `restore_mode: isolated-restic-to-disposable-directory`,
  `restic_restore_exit_code: 0`,
  `verified_by: restic-restore-verify-sha256`;
- `source_latest_age_pull_receipt_sha256` und `restored_files` mit exakt
  vier Einträgen `archive_path`, `bytes`, `sha256` für die wiederhergestellte
  `latest-pull.receipt`, die verschlüsselte Dump-Datei und beide Manifeste.

Die produktbezogene Ausgabe darf bei fehlendem oder inkonsistentem
Commonthing-Backup nicht fälschlich weiter als Erfolg gelten. Fehler der
allgemeinen Root-Probe widerrufen auch diesen spezifischen Nachweis.
Eine unabhängige tatsächliche Entschlüsselung und PostgreSQL-Importprüfung
derselben, per SHA-256 gebundenen ciphertext-Bytes bleibt zwingend.
Keine Behauptung über Entschlüsselung durch Restic selbst: Der neue
Root-Nachweis enthält absichtlich keine age- oder PostgreSQL-Felder.
Der bisherige manuell erzeugte v1-Nachweis bleibt nur als Diagnoseformat
lesbar. Beide Formate sind noch nicht Produktionsautorität.

Der native Produzent ist seit Heim-PC #527 (`f350b264`) aktiv installiert.
Ein echter Root-Restic-Restore und ein echter isolierter PostgreSQL-Import
derselben Bytes wurden anhand der fünf Originalbelege mit diesem
Consumer validiert. Die produktive Übermittlung, Consumer-Adoption und die dauerhafte Produktionszulassung sind weiterhin offen.

### Quellgrenzen-Projektion für die spätere Routinezulassung

`inspect_standing_release_source` ist rein lesend. Sie bindet zwei exakte
Git-Objekte, prüft Abstammung und beide unveränderlichen Renderer-Locks
und zeigt Sondergrenzen an: Datenbankmigration, Produktions-
autorität, CI-Autorität, Runtime-Infrastruktur, nicht gewöhnliche
Dateimodi und unklassifizierte Quellpfade. Unbekannte Pfade sind kein
Nachweis gewöhnlicher Änderungen. Normale Backend-, Frontend-, Test-
und Dependency-Änderungen
sowie ein neuer unveränderlicher Renderer-Lock sind nicht pauschal
ausgeschlossen. Ein neuer OCI-Digest benötigt trotzdem seine unabhängige
Registry- und Release-Evidenz.

Der lesende Nachweis `verify_standing_schaubild_release` bindet den exakten
Consumer-Git-Lock an den jüngsten exakten expliziten Producer-Lauf
für dessen Quellcommit, der erfolgreich abgeschlossen sein muss,, die beiden Jobs build-smoke und publish sowie die
tatsächlich gelesenen GHCR-Bytes. Commit-Tag, Digest, Plattformmanifest und
Config werden anhand SHA-256 und Descriptorgröße geprüft; die Config muss
linux/amd64 und die exakten Source-/Revision-Labels enthalten. Die
Producer-Attempt-Identität wird danach erneut gelesen. Kein Registry-Push,
Image-Pull in den Container-Daemon oder neuer Credential-Pfad; keine
Releaseentscheidung. Der Nachweis umfasst keine Layer-Wiederherstellung
und keine signierte Run-zu-Digest-Attestierung: Workflow-Erfolg und
Registry-Identität sind getrennt beobachtete Fakten. Der Nachweis erweitert
die bestehende UI-Routinefreigabe nicht implizit; nur der ausdrückliche
Schaubild-Opt-in nutzt diesen Nachweis bei der Zulassung.

Die Baseline muss durch den späteren Aufrufer aus der letzten tatsächlich
gesund verifizierten Auslieferung stammen, niemals nur aus dem letzten
Zulassungsreceipt. Die Projektion ist kein Dateipfad-Allowlist-Beweis für
Datenverträglichkeit: Anwendungscode kann auch ohne SQL-Migration Daten
irreversibel verändern. Auch Änderungen an Build-Skripten und Dependency-Quellen innerhalb
von Manifesten werden durch die reine Pfadprojektion nicht semantisch
klassifiziert. Ein belastbarer Kompatibilitäts- und Rückfallnachweis,
exakte CI, aktuelle externe Recovery und die Root-Entscheidung bleiben
separat zwingend. Das Ergebnis enthält ausdrücklich
`release_authorized: false`.

### Echte Backend-Versionswechselprobe

Der bestehende Workflow `Production live contract` baut bei einem Main-Push
mit geändertem API-Quellcode, Build-Skript oder Cargo-Manifest/Lockfile
(bei unveränderten Migrationen, Konfiguration und Toolchain) zwei getrennte
API-Container-Images aus dem vorherigen und dem neuen exakten Git-Commit
mit dem jeweiligen Produktions-Dockerfile. Beide werden einmal gebaut und
anschließend über ihre vollständige, unveränderliche lokale Image-ID gestartet. Ein gezielter Workflow-Dispatch mit
`compatibility_base` (vollständige Vorfahren-SHA) verwendet den gewählten
exakten Workflow-Commit als Ziel; er löst weder Produktionsabnahme noch
Alarm- oder Deployment-Mutationen aus. Der reguläre Zeitplan startet keine
zusätzlichen Builds.

`BackendVersionSwitchProofTests` startet eine disposable, lokal gebundene
PostgreSQL-Instanz mit synthetischen Konten, führt die Sequenz alt → neu → alt
mit denselben Sitzungen und derselben Datenbank aus, prüft Commit und
Build-Zeit jedes Prozesses, Einladungen und Mitgliedschaften, private
persönliche Ereignisse und das unveränderte Migrationsledger. Die neue
Version schreibt tatsächlich Daten, die die alte Version anschließend lesen
und weiterverarbeiten muss. Im OCI-Modus kontrolliert er zusätzlich bei
jedem Start die tatsächliche Container-Image-ID. PostgreSQL und API nutzen
ein eigenes internes Container-Netz und eine temporäre Datenablage. Der
HTTP-Client verwendet per Container-Exec ausschließlich den Loopback-Socket
der API; weder Datenbank noch API veröffentlichen Host-Ports. Der Dev-Login
bleibt auf Loopback und synthetische Testkonten beschränkt. Der Test
verwendet keine Produktionsdaten oder Produktions-Credentials. Container,
Netz und temporäre Daten werden aufgeräumt. Für lokale Diagnose bleibt der
bisherige Binärmodus verfügbar; die CI baut nicht zusätzlich Debug-Binaries.

Nur ein wirklich ausgeführter, erfolgreicher Schritt
`Prove exact API upgrade and rollback on isolated PostgreSQL` ist ein
positiver Testnachweis; zusätzlich wird genau eine OCI-Pass-Zeile mit beiden
exakten Commit-SHAs und beiden vollständigen Image-IDs erzwungen. Ein wegen unveränderter Backend-Eingaben oder besonderer
Quellgrenzen übersprungener Schritt ist keiner. Der vorherige Main-Commit
kann von der letzten gesunden Produktion abweichen; ein solches Paar reicht
nicht zur automatischen Zulassung. Das getestete Paar muss mit der
gesunden Produktionsbaseline und dem Ziel übereinstimmen.

Dieser erste Funktionsnachweis deckt den konkret getesteten Domänen- und
Session-Vertrag ab, nicht alle möglichen Backend-Schreiboperationen,
Worker, Passkeys, externe Effekte oder beliebige Abhängigkeitsänderungen ab.
Die lokal bzw. in CI gebauten Images sind noch nicht die auf dem VPS
bereitgestellten Image-Bytes; ein erneuter Build desselben Commits kann
andere Bytes erzeugen. Erst die Identität des tatsächlich auszuliefernden
Artefakts und der gesunden Produktionsbaseline kann die Bindung herstellen.
Die Test- und Workflow-Quellen dürfen für eine
spätere automatische Zulassung nicht durch den Zielcommit unbemerkt
abgeschwächt werden. Die bestehende Freigabe und Rückrollsperre für
geänderten Backend-Code bleiben bis zum vollständigen Nachweis unverändert.

Die reale Projektion am 30.11.2026 zwischen Live `82ea0628` und Main
`86a65876` hat 67 geänderte Pfade, keine Migrationen, einen neuen
Renderer-Digest sowie Änderungen an CI- und Produktionsautorität gezeigt.
Das ist ein einmaliger kontrollierter Adoption-Fall und kein Beweis,
dass die spätere Normalzulassung zusätzliche manuelle Freigaben braucht.
Der bestehende Reconciler und seine aktuelle Zulassung bleiben unverändert.

### Bereits ausgewähltes lokales API-Image

Der native Starthelfer `scripts/weltgewebe-up` akzeptiert optional
`--api-image-id sha256:<64-stelliger Hexwert>` ausschließlich zusammen mit
`--no-pull --no-build`. Damit wird das bereits lokal vorhandene Image
anhand seiner vollständigen unveränderlichen ID ausgewählt. Der Helfer
verwendet dann zusätzlich `infra/compose/compose.api-image.override.yml`;
dieses Overlay bindet nur API und Such-Worker an dieselbe Image-ID und
setzt deren Pull-Policy auf `never`. Die normale revisionsgebundene
Tag-Auswahl bleibt ohne diesen Parameter unverändert. Das Overlay darf
nicht als gewöhnliche `OVERRIDE_FILE`-Alternative gewählt werden.

Vor Containeränderungen prüft der Helfer die lokale Image-Identität und
das gerenderte Compose-Modell; nach dem Start prüft er die tatsächlich
laufenden Image-IDs beider Dienste. Im begrenzten Migrationsmodus bleibt
dieselbe Image-ID auch bei der Rückkehr zu `verify-applied` gebunden.
Der begrenzte Plan enthält die gewählte ID und die dazugehörige
Umgebung für beide Startbefehle. Fehlende Images, widersprüchliche
Build-Optionen und abweichende Dienstidentitäten werden abgelehnt.

Die Option ist ein technischer Startvertrag, keine Releasezulassung.
Der autorisierte Aufrufer muss die Bindung an den tatsächlich geprüften
Zielcommit und die gesunde Produktionsbaseline zuvor nachweisen. Der
bestehende exakte Releasehelfer verwendet sie noch nicht automatisch;
die Root-Freigabe, Datenverträglichkeit und produktive Rückrollzulassung
bleiben unverändert.

### Exakte Vorbereitung der nativen Restore-Eingabe

Der gemeinsame Quellvalidator prüft die vier Originalrecords vor dem
PostgreSQL-Import. Die neue Vorbereitung in
`scripts/ops/produce-postgres-offhost-recovery-evidence.py` wählt den
historischen Pull anhand der im nativen Restic-Receipt gebundenen
SHA-256 aus `receipts/`, nicht anhand des veränderlichen
`latest-pull.receipt`. Sie verweigert fehlende oder mehrdeutige
historische Identität und prüft beide Manifeste gegen den Snapshot.
Die tatsächlich gelesenen Ciphertext-Bytes werden einmal in ein privates
temporäres Ziel kopiert und anhand Größe und SHA-256 geprüft; dieses
Ziel ist nur innerhalb des Vorbereitungskontexts verfügbar.

Das ist ausschließlich Eingabevorbereitung: weder Entschlüsselung,
PostgreSQL-Import, Authentisierung des nativen Root-Receipts,
Transport noch Produktionsfreigabe. Der zukünftige autorisierte
Produzent muss den tatsächlichen Restore dieser Bytes nachweisen.
Der vollständige Consumer verlangt weiterhin den fünften Originalrecord
und prüft dessen Identität, Zeitpunkt und Ergebnis.

Der separate Adapter `restore_verified_plaintext` nimmt ausschließlich
bereits bereitgestellte Klartextbytes entgegen. Er prüft ihre Größe und
SHA-256 gegen dieselbe native Recovery-Quelle, kopiert sie in ein privates
temporäres Einzelbackup-Verzeichnis und verwendet den vorhandenen
`postgres-restore-proof.sh` für den eigentlichen Import und dessen
Original-Prüfbeleg. Der umgebende Python-Adapter startet das weiterhin
identisch gepinnte PostgreSQL-16-Image ohne impliziten Image-Pull,
mit Netzwerkmodus none und temporärem Datenverzeichnis. Die Container-
Identität wird durch ein zufälliges Ausführungslabel gebunden. Er
übernimmt keine Datenbank-URL, Restore-Ausnahmeschalter oder Container-
Auswahl aus der Umgebung. Start, Bereitschaft und Import sind zeitlich
begrenzt; Bereitschaft wird über TCP-Loopback statt über den temporären
Unix-Socket des Initialisierungsservers geprüft. Erstellung und Start
sind getrennt, sodass nach einem unklaren Create-Timeout kein Start
eines unbekannten Containers erfolgt. Bei Import-Timeout wird die
Prozessgruppe beendet. Die Bereinigung entfernt ausschließlich Container
mit dem eigenen Label und prüft deren Abwesenheit zum Kontrollzeitpunkt.
Bei fehlgeschlagener Bereinigung gibt es keinen erfolgreichen Beleg. Eine späte
daemonseitige Erstellung nach einem Timeout ist damit nicht ausgeschlossen.
Ein systemd-Supervisor muss zusätzlich Abbruch, SIGKILL, verspätete
Containererstellung und Neustart in einer dedizierten Container-Engine
abdecken.
Der rootless Podman-Speicher wird an die tatsächliche Unix-UID gebunden
(Home aus dem Benutzerverzeichnis, Runtime-Pfad aus der UID), nicht an
ein neu erzeugtes Home. Die vertrauenswürdige lokale Containerkonfiguration
bleibt Voraussetzung des späteren autorisierten Dienstes.
Der tatsächliche Prüfbeleg muss Dateiname, Digest, alle sechs Tabellen
und ein innerhalb der Ausführung liegendes Erstellungsdatum bestätigen.
Das Ergebnis enthält Original-Proofbytes und Hash, ausdrücklich
`decryption_provenance_verified: false` und `release_authorized: false`.
Es ist kein produktiv adoptierter externer Recovery-Record.

Die Bibliothek besitzt nun einen kombinierten, nicht autorisierenden
Pfad `produce_unsigned_recovery_bundle`: Sie entschlüsselt die exakt
vorbereiteten Ciphertext-Bytes tatsächlich mit age in das private
temporäre Verzeichnis, prüft den Klartextdigest über den vorhandenen
PostgreSQL-Adapter, erstellt den fünften Originalrecord aus dem tatsächlichen
Restore-Proof und validiert das vollständige Bundle mit dem vorhandenen
Consumer. Der age-Prozess ist auf 120 Sekunden begrenzt; Fehler erzeugen
keinen Recovery-Beleg. Die Funktion nimmt nur lokale absolute Pfade zum
age-Programm und zur Identität entgegen, ist kein CLI
und gibt weder Schlüsselmaterial noch Klartext zurück. Die Herkunft der
ausführenden Instanz ist damit nicht authentisiert; `source_authenticated`,
`decryption_provenance_verified` und `release_authorized` bleiben false.

`read_native_root_receipt()` liest ausschließlich die feste
Root-Probe-Ausgabe `/var/lib/heim-pc-restic-recovery-probe/commonthing-artifact-proof.json`.
Sie prüft die komplette Verzeichniskette, Eigentümer, Schreibrechte,
reguläre Datei ohne Symlink oder Hardlink, Größe und stabile Identität.
Die eigentliche native Quellvalidierung prüft weiterhin die Originalbytes.
`produce_native_recovery_bundle()` verwendet ausschließlich diesen festen
Reader und den festen Archivpfad. Die unveränderliche Service-Software
verwendet die vorhandene private age-Identität, prüft deren Dateirechte,
entschlüsselt und restauriert tatsächlich, bindet den Root-Receipt vor und
nach der Validierung und liefert nur das bestehende native Bundle. Fehlender
Restore, unprivate Credentials, rotierte Quelle oder fehlende Bereinigung
erzeugen kein erfolgreiches Ergebnis. Kein Klartext und keine privaten
Schlüssel im Backup-Archiv, auf commonserver oder in exportierten Receipts.

### Atomare Root-Adoption (implementierter Kandidat)

Die Nutzerentscheidung vom 03.12.2026 verlangt den Rückbau unnötiger
Sicherheitsinfrastruktur. Auf commonserver besitzt der vorhandene
administrative SSH-Operator bereits Root-Autorität; separate Signatur und
Signer-Pin schaffen gegenüber diesem Betreiber keine zusätzliche Grenze.
Der alte delegierte Backup-Import wurde deshalb produktiv deaktiviert.
Die bisherige CLI `--import-external-recovery` wird entfernt, damit etwaige
alte sudoers-Regeln nicht versehentlich den neuen Vertrag autorisieren.

Die neue CLI `--adopt-external-recovery` verwendet dieselbe root-geschützte
Evidence-Datei und dieselben fünf Originalrecords. Sie validiert native
Restic-v2-Evidenz, weist Rückschritte gegenüber einem noch gültigen
adoptierten Beleg ab, schreibt atomar und liest zurück. Identischer Bundle
ist idempotent. Nur die Root-Adoption setzt die persistierte Markierung;
ein rohes Diagnosebundle oder selbst behaupteter Adoptierungsstatus im
Eingang genügt nicht. Der Reader weist `operator_adopted: true` und
`source_authenticated: false` ausdrücklich getrennt aus. Die Adoption
erteilt keine Releasebefugnis. Keine neue Schlüsselidentität oder
SSH-/sudo-Freigabe, kein zweiter Scheduler, keine neue Datenablage.

Der opt-in Integrationstest
`RUN_COMMONTHING_PG_INTEGRATION=1 python3 -B -m unittest discover -s scripts/ci/tests -p test_produce_postgres_offhost_recovery_evidence.py`
verwendet synthetische SQL-Daten, temporäre age-Testidentitäten, den echten
gepinnten PostgreSQL-Container und den vorhandenen Restore- und
Adoptionspfad. Falsche age-Identität, Credential-Rechte, rotierter Root-Receipt,
fehlgeschlagene Bereinigung und keine verbleibenden Restore-Container
werden geprüft. Er beweist keine produktive Wiederherstellung.
`RUN_COMMONTHING_NATIVE_SOURCE_INTEGRATION=1` prüft zusätzlich die reale
Root-Receipt- und Archiv-Ciphertext-Identität, ersetzt aber nicht die
produktive Entschlüsselung und den Import.

Die Anpassung des Heim-PC-Dienstes und seines vorhandenen Transports an den
signaturfreien Producer und die tatsächliche produktive Adoption bleiben
vor Aktivierung nachzuweisen. Keine Provisionierung einer neuen Signieridentität.

### Exakter Required-Gate-Attempt und Recovery-Frische

Der noch nicht in die Routinezulassung eingebundene
`verify_required_main_ci`-Pfad prüft zusätzlich zur erfolgreichen
Workflow-Conclusion den tatsächlichen Job `Required merge gate` des
exakten jüngsten Main-Push-Attempts. Die GitHub-Jobs-Antwort muss vollständig
sein; Job, Run-ID, Attempt, Head-SHA und Erfolg müssen übereinstimmen.
Ein erneutes Lesen des Run-Zustands verweigert Zulassung bei einem
zwischenzeitlich begonnenen oder abgeschlossenen neueren Attempt.
Die Routinezulassung verwendet im V2-Receipt nun die exakte Run-ID, den
Attempt und die Gate-Job-ID. Der öffentliche GitHub-API-Pfad wurde von
commonserver ohne zusätzliche Zugangsdaten erfolgreich geprüft (Main
`d04b6fef`, Run 47062202582, Attempt 1, Gate-Job 144109604916). Bei
fehlender Recovery wird keine CI-Abfrage ausgeführt; ein noch nicht
erfolgreicher Run benötigt nur eine Abfrage, ein erfolgreicher regulärer
Zulassungsversuch drei. Gesunde No-op-Beobachtungen benötigen keine
erneute CI-Abfrage. Vor einem erneuten Routine-Deployment nach Fehlschlag
oder Identitätsdrift prüft der Reconciler die Zulassung unter demselben
Produktionslock neu. Direkte Deploy-Helfer-Aufrufe erneuern eine vorhandene
Routinezulassung ebenfalls unter diesem Lock. Der Timer bleibt unverändert. Kein neuer Token,
keine zusätzliche Review- oder manuelle Freigabeanforderung.

`verify_standing_recovery` verbindet die vom Produktionsoperator adoptierte native Restic-
und PostgreSQL-Evidenz mit dem bereits vorhandenen lokalen Backup- und
Restore-Vertrag. Das Ergebnis bindet die tatsächlich gelesenen lokalen
Manifest- und Restore-Proof-Bytes separat per SHA-256, einschließlich
der jeweils referenzierten Backup-Digests. Der archivierte, tatsächlich restaurierte Pull und
sein Backup müssen beide höchstens 36 Stunden alt sein. Die 48-Stunden-
Diagnosegrenze bleibt unverändert. Ein frischer archivierter Pull beweist
mindestens einen aktuellen erfolgreichen Pull, nicht zwingend den
allerneuesten laufenden Pull. Wenn nur ein neuerer, noch nicht im
Restic-Snapshot gebundener Pull die 36-Stunden-Grenze erfüllt, ist
zusätzliche aktuelle, adoptierte Pull-Evidenz erforderlich; der
Kandidat behauptet diese derzeit nicht.

Der Recovery-Evaluator ist im Quellcode mit der bestehenden eng begrenzten
UI-Routinezulassung verbunden; die produktive Adoption steht aus.
Die weitergehende stehende Freigabe für reguläre Backend-/Renderer-Releases,
tatsächlich gesunde Baseline,
Kompatibilitäts- und Rückfallnachweis, OCI-Evidenz und produktive
Adoption bleiben notwendige Integrationsarbeiten. Der bestehende
Deploy-Helper erzwingt Main und kann keinen älteren gesunden Release
als Rollback aktivieren; ein bloßer alter SHA ist deshalb kein
funktionsfähiger Rückfallplan.

### Exakte Web-Artefaktidentität für den Rückfall

Neue Web-Archive werden im vorhandenen Artefaktverzeichnis nach Commit und
SHA-256 benannt. Ein erneuter Build desselben Commits überschreibt daher keine
bereits geprüften Bytes. Identische Archive werden wiederverwendet; ein
vorhandenes unsicheres oder beschädigtes Archiv wird nicht überschrieben.
Die Bereinigung erhält exakt das im letzten verifizierten Receipt genannte
Archiv sowie die neueste Variante je geschütztem Commit und vorhandene alte
Commit-only-Archive. Weitere Varianten unterliegen weiterhin der bisherigen
Alters- und Anzahlgrenze. Das ist Aufbewahrung, keine Rückfallfreigabe.
