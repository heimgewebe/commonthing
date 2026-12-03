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

## Import-Vorbereitung unter HOLD

Wenn der installierte Produktionsverifier den signierten Recovery-Import noch
nicht unterstützt, kann ein autorisierter Root-Operator den Import separat
vorbereiten. Dazu dient im **geprüften, root-geschützten Checkout** des aktuellen
Main-Commits der Installer `scripts/ops/install-production-reconciler.sh` mit
`--recovery-import-only --commit <exakter-geprüfter-Main-SHA>`.
Der Modus ist mit `--preflight-only` und `--defer-reconcile` unvereinbar.

Er publiziert ausschließlich die aus dem exakten Commit gelesene
Verifier-Datei unter `/usr/local/libexec/weltgewebe-recovery-import-verifier`
und gibt den gelesenen SHA-256 sowie `release_authorized=false` aus.
Der aktive Produktionsverifier, HOLD, Signer-Pin, Deployment-Units,
Tracking-Refs und Timer werden dabei nicht verändert. Ein Import kann anschließend
über den festen Aufruf `/usr/bin/python3 -I -B /usr/local/libexec/weltgewebe-recovery-import-verifier --import-external-recovery`
erfolgen. Der Import erwartet den unabhängig provisionierten root-geschützten
Signer-Pin und einen gültigen signierten Envelope auf stdin. Die Vorbereitung
richtet weder diesen Pin noch einen SSH-/sudo-Zugang ein. Ein eventuell später
eingerichteter Transport darf ausschließlich den festen Import-Aufruf, nicht
beliebige Argumente oder die Installer-Ausführung delegieren.

Der signierte Import ist ein Nachweis, **keine Freigabe**. Erst danach greift
die reguläre Root-Releaseentscheidung und der normale Installations- und
Aktivierungspfad. Bei Änderung des Import-Verifiers ist die kontrollierte
Import-Vorbereitung erneut an die tatsächlich geprüfte Revision zu binden.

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
Schaubild-OCI-Digest, erfolgreiche exakte Main-Push-CI sowie frische vorhandene
lokale Backup- und Restore-Belege (26 beziehungsweise 192 Stunden).
GitHub-Störung, fehlende CI, Scope- oder Recovery-Abweichung lassen den alten
Stand aktiv; besondere Releases benötigen weiterhin eine exakte Entscheidung.

Die automatisch erzeugte, root-eigene Datei
`/etc/weltgewebe/production-routine-release.json` bindet genau einen Zielcommit
und CI-Lauf an den Hash der unveränderten Operatorentscheidung. Alle bestehenden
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
  vorhandenen authentisierten, eng begrenzten Transport zur Produktion
  übermitteln. Root-geschützter Import und Validator prüfen Inhalt,
  Integrität, Quelle, Zeitstempel und Bindung an die restaurierten Artefakte.
  Kein privater age-/Restic-Schlüssel auf commonserver und keine
  beliebige Root-Schreibbefugnis des Recovery-Produzenten. Secret-Zugang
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
  `/etc/weltgewebe/production-external-recovery.json` enthält genau
  `schema_version: 1`, `kind: commonthing.external-recovery-evidence.v1`
  und fünf Textfelder `age_manifest`, `plaintext_manifest`,
  `pull_receipt`, `postgres_receipt`, `restic_receipt` mit unveränderten
  UTF-8-Originalrecords einschließlich ihrer Zeilenenden. Der Reader
  verwendet die vorhandene sichere Eigentümer-/Dateiprüfung, akzeptiert
  keine externen Pfad-, UID- oder Uhr-Overrides und beschränkt die Größe.
  Kein vom Client behaupteter Freigabestatus wird akzeptiert.
- Der read-only CLI-Modus `--check-external-recovery` liefert bei gültiger
  Evidenz JSON mit den abgeleiteten Digests und `release_authorized: false`.
  Er schreibt weder das HOLD noch eine Routinezulassung. Die maximale
  Nachweis-/Datenfrische von 48 Stunden ist hier zunächst nur im
  Kandidatenvertrag enthalten; der jüngste laufende Off-host-Pull
  (36 Stunden) bleibt separat zu prüfen.
- Der root-geschützte Import ersetzt keine Authentisierung des entfernten
  Recovery-Produzenten. Der noch zu implementierende begrenzte Importpfad
  muss die Quelle und tatsächliche Ausführung prüfen; kein beliebiger
  Benutzer darf die Datei erzeugen oder freigeben. Der private Schlüssel
  bleibt auf dem Recovery-Host. Kein Secret-Guard-Bypass.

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
Consumer validiert. Der signierte Transport, die produktive Consumer-
Adoption und die dauerhafte Produktionszulassung sind weiterhin offen.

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

Die reale Projektion am 30.11.2026 zwischen Live `82ea0628` und Main
`86a65876` hat 67 geänderte Pfade, keine Migrationen, einen neuen
Renderer-Digest sowie Änderungen an CI- und Produktionsautorität gezeigt.
Das ist ein einmaliger kontrollierter Adoption-Fall und kein Beweis,
dass die spätere Normalzulassung zusätzliche manuelle Freigaben braucht.
Der bestehende Reconciler und seine aktuelle Zulassung bleiben unverändert.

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
PostgreSQL-Import, Authentisierung des nativen Root-Receipts, Signatur,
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
Bei fehlgeschlagener Bereinigung gibt es keine Signatur. Eine späte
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
Es ist kein signierter externer Recovery-Record.

Die Bibliothek besitzt nun einen kombinierten, nicht autorisierenden
Pfad `produce_unsigned_recovery_bundle`: Sie entschlüsselt die exakt
vorbereiteten Ciphertext-Bytes tatsächlich mit age in das private
temporäre Verzeichnis, prüft den Klartextdigest über den vorhandenen
PostgreSQL-Adapter, erstellt den fünften Originalrecord aus dem tatsächlichen
Restore-Proof und validiert das vollständige Bundle mit dem vorhandenen
Consumer. Der age-Prozess ist auf 120 Sekunden begrenzt; Fehler erzeugen
keinen Recovery-Beleg. Die Funktion nimmt nur lokale absolute Pfade zum
age-Programm und zur Identität entgegen, ist kein CLI oder Signaturdienst
und gibt weder Schlüsselmaterial noch Klartext zurück. Die Herkunft der
ausführenden Instanz ist damit nicht authentisiert; `source_authenticated`,
`decryption_provenance_verified` und `release_authorized` bleiben false.

`read_native_root_receipt()` liest ausschließlich die feste
Root-Probe-Ausgabe `/var/lib/heim-pc-restic-recovery-probe/commonthing-artifact-proof.json`.
Sie prüft die komplette Verzeichniskette, Eigentümer, Schreibrechte,
reguläre Datei ohne Symlink oder Hardlink, Größe und stabile Identität.
Die eigentliche native Quellvalidierung prüft weiterhin die Originalbytes.
`produce_signed_recovery_envelope()` verwendet ausschließlich diesen
festen Reader und den festen Archivpfad. Sie nimmt weder einen
beliebigen Bundle-Text noch einen Root-Receipt-Pfad vom Aufrufer entgegen.
Die Funktion prüft absolute Credential-Pfade auf private reguläre
Dateien, führt Entschlüsselung und den überwachten Restore selbst aus,
validiert das vollständige Bundle, bindet den Root-Receipt erneut vor
und nach Signatur und signiert die exakten UTF-8-Bytes mit dem bestehenden
SSHSIG-Namespace. Ein fehlgeschlagener Restore, öffentliche Credential-
Rechte oder eine Receipt-Rotation erzeugen keinen Envelope. Sie
verwendet den bestehenden Consumer-Vertrag; sie ändert keinen HOLD
oder Freigabezustand.

Der autorisierte Dienst muss die ausführende Software und Schlüssel
in seiner eigenen Vertrauensdomäne halten. Die private Dateiprüfung
der Bibliothek ersetzt weder die geschützte Credential-Provisionierung
noch die Bindung an einen unveränderlichen Service. Der Container-
Supervisor innerhalb der Funktion ersetzt nicht die systemd-
Aufräumarbeiten nach erzwungenem Prozessabbruch oder Neustart.
Das private Signatur-Credential darf nicht in der gewöhnlichen
Grabowski-Benutzerumgebung verfügbar gemacht werden.

Der vorhandene lokale private age-Schlüssel liegt derzeit außerhalb der
konfigurierten Grabowski-Secret-Roots; ein Secret-Inspect wurde vor
Schlüsselzugriff abgewiesen. Keine Freigabe, Schlüsselverschiebung,
Offenlegung oder generische Ausführung als Ersatz für den autorisierten
Credential-Pfad. Der bereits vorhandene Root-Nachweis ist davon unabhängig.
Kein Klartext wird im Backup-Archiv abgelegt.

Der opt-in Integrationstest
`RUN_COMMONTHING_PG_INTEGRATION=1 python3 -B -m unittest discover -s scripts/ci/tests -p test_produce_postgres_offhost_recovery_evidence.py`
verwendet synthetische SQL-Daten, echte temporäre age- und SSH-Signatur-
Testschlüssel, den gepinnten PostgreSQL-Container, den bestehenden
Shell-Import-Proof-Helfer, die neue Signaturfunktion und den realen
signierten Import/Read-Consumer. Nur im synthetischen Test wird der
feste Root-Receipt-Reader durch ein Fixture ersetzt. Falsche age-Identität,
Credential-Rechte, rotierter Root-Receipt, fehlgeschlagener Start,
fehlgeschlagene Bereinigung, Signaturwiderruf und keine verbleibenden
zusätzlichen Restore-Container werden geprüft. Der Test benötigt age, age-keygen und
ssh-keygen; er liefert ausdrücklich keinen Nachweis über produktive
Backup-Daten oder produktive Schlüssel-/Signaturautorität.

Mit `RUN_COMMONTHING_NATIVE_SOURCE_INTEGRATION=1` ist derselbe Testlauf
um eine lesende aktuelle Prüfung der tatsächlichen Root-Receipt- und
Archiv-Ciphertext-Identität erweiterbar. Sie ersetzt nicht die produktive
Entschlüsselung, den PostgreSQL-Import oder signierten Transport.

### Authentisierter atomarer Recovery-Import (implementierter Kandidat)

Der bestehende Verifier akzeptiert einen signierten Evidence-Envelope über
`--import-external-recovery` (begrenztes stdin, root-only). Die Signatur
bindet die unveränderten UTF-8-Bytes des oben definierten Bundles; das
Transportprotokoll selbst muss keine zusätzlichen Vertrauensbehauptungen
liefern. Dafür werden OpenSSH-SSHSIG und ein separat gepinnter Ed25519-
Recovery-Signer verwendet, keine neue allgemeine SSH- oder Rootfreigabe.

Der Envelope enthält exakt `schema_version: 1`,
`kind: commonthing.signed-recovery-evidence.v1`, `bundle` (originaler
JSON-Text) und `signature` (armierte SSH-Signatur).
Namespace: `commonthing-production-recovery-v1`; Principal:
`heim-pc-commonthing-recovery`. Die root-geschützte Datei
`/etc/weltgewebe/production-recovery-signer.json` enthält genau
`schema_version: 1`, `kind: commonthing.recovery-signer.v1` und
`public_key` (ein Ed25519-Public-Key ohne Kommentar). Diese Datei wird
ausschließlich über die kontrollierte Adoption eingerichtet; weder
Envelope noch CLI können einen Schlüssel wählen, erzeugen oder ersetzen.

Der Import prüft Signatur und komplette native v2-Restore-Evidenz, weist
Rückschritte gegenüber einem noch gültigen authentisierten Beleg ab,
veröffentlicht nur in der vorhandenen root-geschützten Evidence-Datei,
atomar und mit fsync und Readback. Identischer Bundle-Inhalt ist idempotent.
Jeder spätere Read prüft die Signatur gegen den aktuellen Pin erneut; das
Entfernen oder Ändern des Pins widerruft den alten Nachweis. Das ältere
unsignierte Diagnoseformat wird ausdrücklich mit
`source_authenticated: false` und dem CLI-Status
`evidence_unauthenticated_diagnostic` ausgewiesen; signed v1-Restic-Diagnosebelege
werden nicht als native Produzentenevidenz importiert. Die Ausgabe des
Imports bleibt `release_authorized: false`.

**Noch nicht eingerichtet:** Die implementierte Signaturfunktion ist
noch nicht als fest gebundener, vertrauenswürdiger Recovery-Dienst auf
dem Heim-PC installiert. Die getrennte Host-Vertrauensdomäne, die
provisionierten Credentials, der überwachte Service-Lebenszyklus und
die laufende Ausführung mit echten Backup-Daten bleiben nachzuweisen. Ein beliebig beschreibbares User-
Receipt oder ein dem Operator frei zugänglicher Signaturschlüssel ist
kein hinreichender Produzentenbeweis. Private Schlüssel bleiben außerhalb
von Git, ChatGPT, Produktionshost und den exportierten Receipts. Der
vorhandene Backup-Transport ist bislang nur in Richtung Heim-PC
nachgewiesen; der genaue automatisierte Zustellpfad und die kontrollierte
Pin-Provisionierung sind noch zu integrieren. Kein zusätzlicher allgemeiner
SSH-Zugriff wird vorausgesetzt. Auch die aktuelle lokale Produktion hat
den neuen Verifier noch nicht adoptiert.

### Exakter Required-Gate-Attempt und Recovery-Frische

Der noch nicht in die Routinezulassung eingebundene
`verify_required_main_ci`-Pfad prüft zusätzlich zur erfolgreichen
Workflow-Conclusion den tatsächlichen Job `Required merge gate` des
exakten jüngsten Main-Push-Attempts. Die GitHub-Jobs-Antwort muss vollständig
sein; Job, Run-ID, Attempt, Head-SHA und Erfolg müssen übereinstimmen.
Ein erneutes Lesen des Run-Zustands verweigert Zulassung bei einem
zwischenzeitlich begonnenen oder abgeschlossenen neueren Attempt.
Der bestehende `verify_main_ci`-Pfad der v1-Routinezulassung bleibt bei
einer exakten Run-Abfrage und unverändertem Receipt (CI-Run-ID).
Vor Adoption des stärkeren Gates sind Abfragebudget, Authentisierung
und der exakte Jobname im realen Reconciler nachzuweisen. Dies ist keine
zusätzliche Review- oder manuelle Freigabeanforderung.

`verify_standing_recovery` verbindet die authentisierte native Restic-
und PostgreSQL-Evidenz mit dem bereits vorhandenen lokalen Backup- und
Restore-Vertrag. Das Ergebnis bindet die tatsächlich gelesenen lokalen
Manifest- und Restore-Proof-Bytes separat per SHA-256, einschließlich
der jeweils referenzierten Backup-Digests. Der archivierte, tatsächlich restaurierte Pull und
sein Backup müssen beide höchstens 36 Stunden alt sein. Die 48-Stunden-
Diagnosegrenze bleibt unverändert. Ein frischer archivierter Pull beweist
mindestens einen aktuellen erfolgreichen Pull, nicht zwingend den
allerneuesten laufenden Pull. Wenn nur ein neuerer, noch nicht im
Restic-Snapshot gebundener Pull die 36-Stunden-Grenze erfüllt, ist
zusätzliche authentisierte aktuelle Pull-Evidenz erforderlich; der
Kandidat behauptet diese derzeit nicht.

Der neue Recovery-Evaluator ist noch nicht an aktive Routinezulassung
angeschlossen. Dauerhaftes Root-Opt-in, tatsächlich gesunde Baseline,
Kompatibilitäts- und Rückfallnachweis, OCI-Evidenz und produktive
Adoption bleiben notwendige Integrationsarbeiten. Der bestehende
Deploy-Helper erzwingt Main und kann keinen älteren gesunden Release
als Rollback aktivieren; ein bloßer alter SHA ist deshalb kein
funktionsfähiger Rückfallplan.
