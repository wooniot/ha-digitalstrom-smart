# Digital Strom Smart für Home Assistant

[![HACS Badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/wooniot/ha-digitalstrom-smart)](https://github.com/wooniot/ha-digitalstrom-smart/releases)

Eine zonenbasierte, eventgesteuerte Home Assistant Integration für **Digital Strom** Hausautomationssysteme. Entwickelt von [Woon IoT BV](https://wooniot.nl) — Digital Strom Installationsspezialisten.

> [English](README.md) | **Deutsch** | [Nederlands](README.nl.md)

## Voraussetzungen

- **Digital Strom Server**: dSS20 oder neuer (Firmware 1.19.x+)
- **Home Assistant**: 2024.1.0 oder neuer
- **Verbindung**: Lokaler Netzwerkzugang zum dSS (HTTPS, Standardport 8080)

> Diese Integration verbindet sich direkt über das lokale Netzwerk mit Ihrem dSS. Keine Cloud-Verbindung oder digitalstrom.net-Konto erforderlich.

## Warum diese Integration?

Im Gegensatz zu herkömmlichen Integrationen, die jedes Gerät einzeln abfragen, nutzt Digital Strom Smart die **szenenbasierte Architektur**, für die Digital Strom entwickelt wurde:

| | Herkömmlicher Ansatz | Digital Strom Smart |
|--|---------------------|-------------------|
| **Steuerung** | Einzelne Gerätebefehle | Zonen-Szenen (ein Befehl, alle Geräte reagieren) |
| **Status-Updates** | Polling alle 10-30s pro Gerät | Echtzeit Event-Subscription |
| **dS485-Bus-Lesezugriffe** | Ein serieller Buszugriff pro Gerät, pro Poll | Keine im Ruhezustand — ereignisgesteuert; geräteweises Sensor-/Leistungs-Polling über den Bus ist deaktiviert |
| **dSS-Web-API-Last** | ~50+ Anfragen/Min (10 Zonen), jede löst einen Buszugriff aus | ~25-35 leichte Anfragen/Min, alle aus dem dSS-Cache bedient + 1 dauerhafte Event-Verbindung |
| **Risiko** | Kann den dSM-Metering-Controller aushungern und apartments.xml beschädigen | Sicher — nur cache-bediente API-Aufrufe, kein geräteweises Bus-Polling |

> **Hinweis zur realen Last (Dank an René van der Gaag für den Hinweis).** Frühere Versionen dieser Tabelle nannten „~0,4 Anfragen/Min", was die tatsächliche Zahl untertrieb. Die Integration hält den **dS485-Bus** tatsächlich weitgehend im Leerlauf — und genau das ist die entscheidende Last, denn geräteweise Buszugriffe hungern den dSM-Metering-Controller aus. Sie erzeugt aber einen bescheidenen, stetigen Strom **cache-bedienter HTTP-Aufrufe** an die dSS-Web-API: ein Geräte-Poll alle 5 s (Kontakte/Türen/Ausgangszustände, ein `apartment/getDevices`-Aufruf), ein ~30-s-Zyklus mit Verbrauch/Temperatur/Stromkreis/Status-Aufrufen und eine Long-Poll-`event/get`-Verbindung. Auf einer laufenden Installation ergibt das rund **25-35 Anfragen pro Minute** (etwas mehr mit den Pro-Klima-/Sensorfunktionen und vielen Joker-Aktoren). Keiner davon berührt den dS485-Bus, daher sind sie für den dSS günstig zu bedienen.

## Funktionen

### Kostenlos

- **Zonenbasierte Beleuchtung** mit Helligkeitssteuerung (Dimmen via `setValue`)
- **Zonenbasierte Beschattung** (Jalousien/Rollläden) mit Positionssteuerung und Richtungsumkehr
- **Individuelle Joker-Schalter** — jeder Joker-Aktor erhält eine eigene Switch-Entität mit dem Gerätenamen aus dem dS Konfigurator
- **Joker-Binärsensoren** — Kontaktsensoren, Rauchmelder, Türkontakte werden automatisch als Binärsensoren mit der richtigen Geräteklasse erkannt
- **Szenenaktivierung** mit importierten dS-Szenennamen (die empfohlene Methode zur Steuerung von Digital Strom)
- **Temperatursensoren** pro Zone (auch Räume ohne Heizung, aus allen verfügbaren Quellen: Zonensensoren, Gerätesensoren)
- **Gerätesensoren** — Ulux und ähnliche Geräte stellen CO2, Helligkeit, Temperatur und Feuchtigkeit als einzelne Sensor-Entitäten bereit
- **Leistungsüberwachung auf Wohnungsebene** — Gesamtverbrauch (W)
- **Alarm-Binärsensoren** — Feuer/Brand, Alarm 1-4, Panik und Türklingel als Binärsensoren unter dem Digital-Strom-Server-Gerät, mit Live-Updates aus dSS-Alarmereignissen
- **Systemszenen als Schalter** — Panik, Feuer/Brand, Alarm 1-4 und Türklingel wohnungsweit aus HA auslösen (über `apartment/callScene`); jeder Schalter liest den echten dSS-Zustand zurück und kehrt von selbst auf Aus zurück, wenn der dSS die Szene ignoriert
- **Umgebungszustände** — Tag/Nacht, Dämmerung, Tageslicht und Urlaub vom dSS als schreibgeschützte Binärsensoren
- **Eventgesteuert** — sofortige Status-Updates bei Betätigung eines Wandschalters
- **Szenen für alle Gruppen** — Licht-, Beschattungs- und Heizungsszenen

### Pro

Erweiterte Funktionen mit einem Pro-Lizenzschlüssel von [wooniot.nl/pro](https://wooniot.nl/pro):

- **Apple Home in einem Schritt** — der Dienst `setup_apple_home` erstellt eine übersichtliche HomeKit Bridge: pro Raum ein Licht (ein/aus/dimmen), die **Stimmungsschalter** und die Raumthermostate. Keine Flut von Szenen-Tasten in der Home-App; nach Änderungen erneut ausführen, ohne neue Kopplung
- **Stimmungsschalter** — jede im dS Configurator benannte Szene (z. B. "Gemütlich", "Abend") wird pro Raum ein Schalter, der **eingeschaltet bleibt, solange die Szene aktiv ist** (auch nach einem Wandtaster). Gemacht für Apple Home und Siri, wo eine normale Szene eine Taste ohne Zustand ist
- **Klimasteuerung** — Zieltemperatur, Voreinstellungen (Komfort, Sparen, Nacht, Urlaub), Heiz- und Kühlerkennung
- **Anwesenheitsmodus** — Anwesenheitsstatus der Wohnung lesen und setzen (Anwesend, Abwesend, Schlafen, …) als Select-Entität
- **Benutzerdefinierte Aktionen** — im dSS Konfigurator angelegte Aktionen erscheinen als Home-Assistant-**Buttons**
- **Benutzerdefinierte Zustände** — eigene und wohnungsweite dSS-Zustände erscheinen als **Sensoren / Binärsensoren** mit Live-Updates aus `stateChange`-Ereignissen
- **Energie pro Stromkreis (dSM)** — Leistung **und** kumulierte kWh pro dSM-Zähler, jeder als eigenes Gerät, bereit für das **HA Energie-Dashboard**
- **Wohnungs-kWh-Sensor** — aggregierte kumulierte Energie über alle dSMs (Energie-Dashboard)
- **Bewegung pro Zone** — Bewegungs-Binärsensoren pro Zone aus den dSS-Zuständen `zone.X.motion`
- **Störung & Wartung** — aggregierte Diagnose-Binärsensoren, die melden, wenn eine Komponente eine Störung oder Wartungsbedarf meldet
- **Außenwettersensoren** — Temperatur, Feuchtigkeit, Helligkeit, Windgeschwindigkeit, Windböen, Luftdruck (Wetterstation), zusätzlich stationslose Außentemperatur + Sonnenstand aus dem dSS-Wetterdienst
- **Regenerkennung** — Echtzeit-Regensensor über dSS-System-Protection-Ereignisse
- **Wetterschutz-Sensoren** — Wind-/Regenschutz-Szenenzustände als Binärsensoren
- **Geräteidentifikation** — Gerät blinken lassen zur Identifikation
- **Szenen speichern** — aktuelle Ausgabewerte als neue Szene speichern
- **Bereichsszenen** — voller Szenenbereich (6-9, 10-14, 20-24, 30-34, 40-44) plus alle benutzerdefinierten Szenen aus dem dSS

#### Pro-Lizenz

Geben Sie Ihren Pro-Lizenzschlüssel in den Integrationsoptionen ein (**Einstellungen > Geräte & Dienste > Digital Strom Smart > Konfigurieren**). Lizenztypen:

| Typ | Laufzeit | Preis |
|-----|----------|-------|
| Testversion | 30 Tage | Kostenlos (Anfrage über [wooniot.nl/pro](https://wooniot.nl/pro)) |
| Jährlich | 365 Tage | €29/Jahr |
| Lebenslang | Permanent | €89 einmalig |

## Installation

### HACS (empfohlen)

1. HACS in Home Assistant öffnen
2. Oben rechts auf das Drei-Punkte-Menü (⋮) klicken
3. **Benutzerdefinierte Repositories** wählen
4. Diese URL hinzufügen: `https://github.com/wooniot/ha-digitalstrom-smart`
5. Kategorie: **Integration**
6. Auf **Hinzufügen** klicken
7. Jetzt nach "Digital Strom Smart" suchen und auf Installieren klicken
4. Home Assistant neu starten

### Manuell

1. Neueste Version von [GitHub](https://github.com/wooniot/ha-digitalstrom-smart/releases) herunterladen
2. `custom_components/digitalstrom_smart/` in Ihr HA-Konfigurationsverzeichnis kopieren
3. Home Assistant neu starten

## Konfiguration

1. Gehen Sie zu **Einstellungen > Geräte & Dienste > Integration hinzufügen**
2. Suchen Sie nach **Digital Strom**
3. Geben Sie die **IP-Adresse** und den **Port** (Standard 8080) Ihres dSS ein
4. Verbindung in der dSS-Administrationsoberfläche genehmigen:
   - Öffnen Sie die dSS-Weboberfläche im Browser
   - Gehen Sie zu **System > Zugriffsberechtigung**
   - Finden Sie **WoonIoT HA Connect** und aktivieren Sie das Kontrollkästchen
5. Auf Absenden klicken — die Integration erkennt automatisch alle Zonen und Geräte

### Optionen

Nach der Einrichtung können Sie in den Integrationsoptionen:
- **Zonen auswählen**, die in Home Assistant eingebunden werden sollen
- **Beschattungsrichtung umkehren**, falls Jalousien/Rollläden in die falsche Richtung fahren
- **Pro-Lizenzschlüssel eingeben**, um erweiterte Funktionen freizuschalten
- **Anonyme Nutzungsstatistiken ausschalten** (standardmäßig an; siehe [Datenschutz & Telemetrie](#datenschutz--telemetrie))

## Nach einem dSS-Firmware-Update (z. B. 1.19.13)

Ein Firmware-Update des dSS kann drei Dinge ändern, die die Anbindung betreffen. Die Integration fängt dies jetzt automatisch ab, aber gut zu wissen:

- **Die IP-Adresse kann sich ändern** (DHCP). Die Integration stellt die IP per Auto-Erkennung selbst wieder her, aber eine **feste IP oder DHCP-Reservierung** für das dSS vermeidet das vollständig. **Empfohlen.**
- **Das App-Token kann ungültig werden.** Home Assistant zeigt dann eine Meldung **„Erneute Authentifizierung erforderlich"**. Klicken Sie darauf, genehmigen Sie das neue Token in der dSS-Weboberfläche (**System > Zugriffsberechtigung**) und klicken Sie auf Senden. Ihre Einstellungen, Pro-Lizenz und Entitäten bleiben erhalten — ein erneutes Koppeln ist nicht nötig.
- **Die interne dSS-Kennung kann sich ändern.** Dadurch kann eine **Pro-Lizenz vorübergehend getrennt** werden. Dies wird auf unserer Seite (serverseitig) automatisch neu gebunden; funktioniert Pro nach einem Update nicht mehr, wenden Sie sich an info@wooniot.nl.

> **Tipp:** Eine feste IP für das dSS verhindert die Hälfte der Probleme. Prüfen Sie nach einem großen Firmware-Sprung, ob alle Entitäten wieder Werte anzeigen.

## Erstellte Entitäten

Für jede Zone mit Geräten:
- `light.<zone>_light` — Zonen-Lichtsteuerung (Ein/Aus/Helligkeit)
- `cover.<zone>_cover` — Zonen-Beschattung (Öffnen/Schließen/Position)
- `scene.<zone>_<szenenname>` — dS-Voreinstellungen aktivieren (mit benutzerdefinierten Namen aus dS)
- `sensor.<zone>_temperature` — Zonentemperatur (aus allen verfügbaren Quellen)

Individuelle Joker-Geräte:
- `switch.<zone>_<gerätename>` — Einzelgeräte-Steuerung (Aktoren mit outputMode > 0)
- `binary_sensor.<zone>_<gerätename>` — Kontakt-/Rauch-/Türsensoren (Geräte mit outputMode == 0)

Gerätesensoren (Ulux usw.):
- `sensor.<zone>_<gerät>_temperature` — Gerätetemperatur
- `sensor.<zone>_<gerät>_humidity` — Gerätefeuchtigkeit
- `sensor.<zone>_<gerät>_co2` — Geräte-CO2-Wert
- `sensor.<zone>_<gerät>_brightness` — Gerätehelligkeit

> **Hinweis:** Sensoren für Geräte-Leistung (W) und Geräte-Energie (Wh) wurden in v3.7.6 entfernt. Ihr Auslesen erforderte das Pollen des dSS-Sensorbusses, was den dSM-Messcontroller aushungerte und die dSM-Energiewerte verfälschte. Leistung und Energie werden jetzt nur noch auf dSM-(Stromkreis-)Ebene gemessen — siehe *Pro Stromkreis (dSM-Zähler)* unten.

Wohnungsebene (Kostenlos):
- `sensor.dss_power_consumption` — Gesamtleistung (Watt)

Alarm- & Systemzustände (Digital-Strom-Server-Gerät) — **Kostenlos**:
- `binary_sensor.dss_fire` — Feueralarm (Brand), Geräteklasse: smoke
- `binary_sensor.dss_alarm_1` … `alarm_4` — Alarmzustände 1-4
- `binary_sensor.dss_panic` / `dss_doorbell` — Panik / Türklingel
- `binary_sensor.dss_frost` / `hail` / `wind` / `rain` — Wetter-/Schutzzustände (schreibgeschützt)
- `binary_sensor.dss_daynight` / `twilight` / `daylight` / `holiday` — Umgebungszustände (schreibgeschützt)
- `switch.dss_fire`, `switch.dss_alarm_1` … `alarm_4`, `switch.dss_panic`, `switch.dss_doorbell` — Lösen die passende Wohnungsszene über `apartment/callScene` aus. Der Schalter spiegelt den echten dSS-Zustand und kehrt von selbst auf Aus zurück, wenn der dSS die Szene ignoriert

Pro Stromkreis (dSM-Zähler) — **Pro**:
- `sensor.<circuit_name>_power` — Leistung pro dSM-Zähler (jeder Zähler als eigenes Gerät)
- `sensor.<circuit_name>_energy` — Kumulierte Energie pro dSM (kWh, `total_increasing`)
- `sensor.dss_energy_consumption` — Wohnungsweite kWh, Summe aller dSMs (Energie-Dashboard)

> **Unterstützte dSM-Zähler:** dSM12, dSM20 und dSM25 werden gemessen (Leistung **und** Energie). Der End-of-Life-dSM11 wird ausgeschlossen, da er keine zuverlässige Messung liefert.

Benutzerdefinierte Aktionen & Zustände (Wohnung) — **Pro**:
- `button.<aktionsname>` — Ein Button pro im dSS Konfigurator definierter Aktion
- `sensor.<zustandsname>` / `binary_sensor.<zustandsname>` — Eine Entität pro eigenem/wohnungsweitem Zustand

Weitere Pro-Entitäten (Lizenz erforderlich):
- `climate.<zone>_climate` — Zonen-Klimasteuerung mit Zieltemperatur
- `select.<...>_presence` — Anwesenheitsmodus der Wohnung (Anwesend / Abwesend / Schlafen / …)
- `binary_sensor.<zone>_motion` — Bewegung pro Zone (dSS-Zustände `zone.X.motion`)
- `binary_sensor.dss_malfunction` / `dss_service` — Aggregierte Störung / Wartungsbedarf (Diagnose)
- `sensor.dss_outdoor_*` — Außenwetterstation-Sensoren
- `sensor.dss_ws_outdoor_temperature` / Sonnenstand — Stationslose Außendaten aus dem dSS-Wetterdienst
- `binary_sensor.dss_rain` — Regenerkennung

## Dienste

| Dienst | Beschreibung | Pro |
|--------|--------------|-----|
| `digitalstrom_smart.call_scene` | Szene aktivieren (zone_id, group, scene_number) | |
| `digitalstrom_smart.blink_device` | Gerät blinken lassen zur Identifikation (dsuid) | Ja |
| `digitalstrom_smart.save_scene` | Aktuelle Ausgabewerte als Szene speichern | Ja |
| `digitalstrom_smart.setup_apple_home` | Eine HomeKit Bridge für Apple Home mit Raumlichtern, Stimmungsschaltern und Thermostaten erstellen/aktualisieren (Optionen: include_moods, include_thermostats). Beim ersten Mal erscheint der Kopplungs-QR-Code als Benachrichtigung. Räume danach in der Home-App zuweisen | Ja |

## Hinweise zur Klimasteuerung

### Passive Kühlung
Digital Strom verwendet **passive Kühlung** — der dSS steuert die Kühlleistung nicht aktiv. Wenn das System in den Kühlmodus wechselt:
- Die Klimaentität zeigt **Cooling** in Home Assistant
- Beim Anpassen der Zieltemperatur wird die Entität kurzzeitig als **Idle** angezeigt — das ist normal
- Das Zurückschalten auf Heizung dauert 1–2 Minuten (wird vom dSS gesteuert)
- Der im dSS konfigurierte minimale Sollwert gilt während des Kühlmodus

## Architektur

```
Home Assistant
  │
  └── Digital Strom Smart
        │
        ├── Event Listener (Long-Poll)
        │     ├── callScene / undoScene → Licht, Beschattung, Schalter, Szenen
        │     ├── zoneSensorValue → Temperatursensoren
        │     ├── deviceSensorValue → Gerätesensoren (Ulux CO2/Lux/Temp)
        │     └── stateChange → Binärsensoren (Kontakte, Rauch, Tür)
        │
        ├── Polling (alle 5 Min.)
        │     ├── getConsumption → Energiesensor
        │     ├── getTemperatureControlValues → Zonentemperaturen
        │     └── PRO: getSensorValues, getCircuits, Klimastatus
        │
        └── Befehle
              ├── callScene / setValue → Zonen-Licht, Beschattung, Szenen
              └── device/turnOn / turnOff → Individuelle Joker-Schalter
```

**Gut zu wissen.** Die Integration spricht über das Netzwerk mit dem dSS, jeder Befehl und jede Statusänderung ist also ein Hin und Zurück. Für Logik, die sofort sein muss - eine Lampe, die einem Tastendruck folgen soll, oder eine Verriegelung, auf die Sie sich verlassen - ist das dS-System selbst der bessere Ort: im dSS hinterlegen und Home Assistant mitlesen lassen. Digital Strom Smart ist dafür gebaut, Ihre Installation in Home Assistant sichtbar und bedienbar zu machen, nicht um den dSS als Echtzeitregler zu ersetzen.

## Unterstützte Hardware

- **dSS20** (Minimum) oder neuerer Digital Strom Server
- Alle Digital Strom Gerätetypen: GE (Licht), GR (Beschattung), SW (Joker/Schwarz), BL (Klima/Heizung)
- Joker-Aktoren (Relais, Schalter) — einzeln steuerbar
- Joker-Sensoren (Kontakte, Rauchmelder, Türsensoren) — automatische Geräteklassenerkennung
- Ulux und ähnliche Multisensor-Geräte (CO2, Helligkeit, Temperatur, Feuchtigkeit)
- dSM-Zähler (Energieüberwachung)
- Außenwetterstationen (Temperatur, Feuchtigkeit, Helligkeit, Wind, Luftdruck, Regen)
- Klimazonen (Heizung und Kühlung)

## Übersetzungen

Digital Strom Smart unterstützt mehrere Sprachen für alle Entitätsnamen, Konfigurationsbildschirme und Statuswerte:

| Sprache | Status |
|---------|--------|
| English | Vollständig |
| Nederlands (Niederländisch) | Vollständig |
| Deutsch | Vollständig |

Home Assistant verwendet automatisch die richtige Sprache basierend auf Ihrer Systemspracheinstellung. Möchten Sie eine Übersetzung hinzufügen? PRs willkommen — erstellen Sie einfach eine neue JSON-Datei in `custom_components/digitalstrom_smart/translations/`.

## Änderungsprotokoll

### v4.3.0-beta4 (2026-11-30) — Fix: Binärsensoren fälschlicherweise aktiv nach teilweiser Zonenszene

- **Fix #62: Binärsensoren schalten nicht mehr mit, wenn nur ein Teil der Geräte in einer Zone eingeschaltet wird.** Wenn eine Szene nur einen Teil der Geräte in einer Zone einschaltet, gibt die dSS-API `getDevices` für jedes Gerät in der Gruppe `binaryInputs[0]["state"]=1` zurück — auch für Geräte, deren Ausgang ausgeschaltet blieb. Die Integration gleicht den Binärzustand nun mit dem eigenen `on`-Flag des Geräts aus derselben API-Antwort ab. Für Ausgangsgeräte, die ausgeschaltet sind, wird der Binärzustand unterdrückt. Reine Binäreingänge (Taster, PIR, Kontakte) sind nicht betroffen. Keine zusätzlichen API-Aufrufe, keine zusätzliche dSS-Last.

### v4.3.0-beta3 (2026-11-30) — Code bereinigt, keine funktionale Änderung

- Alle Kommentare, Beschreibungen und Logmeldungen im Code sind jetzt Englisch und kürzer; Logzeilen mischen nicht mehr Niederländisch und Englisch.
- Ungenutzter Code und Importe entfernt. Das Verhalten ist unverändert (geprüft durch Vergleich der Codestruktur vorher und nachher).

### v4.3.0-beta2 (2026-11-30) — Ausschalter für Telemetrie, geprüftes TLS, Apple Home

- **Telemetrie: echter Ausschalter.** Der anonyme tägliche Ping ist standardmäßig an und lässt sich unter Einstellungen > Geräte & Dienste > Digital Strom Smart > Konfigurieren ausschalten. Aus heißt: es wird nichts gesendet, auch kein wartender Wiederholungsversuch.
- **Geprüftes TLS.** Der Ping nutzt den gemeinsamen HTTP-Client von Home Assistant; das Serverzertifikat wird geprüft.
- **Sichere Upgrade-Meldung.** Titel, Text und Link sind fest in der Integration; der Server gibt nur an, welche Meldung gilt.
- **Verwaiste Apartment-States werden entfernt**, wenn der dSS sie nicht mehr liefert, und ihre Namen sind lesbar (aus v4.2.11).
- **Pro: Apple Home** (aus v4.3.0-beta1): Stimmungsschalter pro Raum und der Dienst `setup_apple_home` für eine aufgeräumte HomeKit Bridge.

### v4.2.10 (2026-11-22) — Thermostat-Sollwert kehrt nach 1–2 Minuten nicht mehr zurück

- **Fix #61: Zieltemperatur bleibt auf dem eingestellten Wert.** Nach dem Schreiben eines neuen Sollwerts in Home Assistant kehrte der Temperaturschieberegler innerhalb von 1–2 Minuten auf den alten Wert zurück. Ursache: Der Coordinator ersetzt das komplette Klimastatus-Dict bei jedem Poll, und der DSS kann bis zu ~60 s benötigen, um den neuen Comfort-Sollwert in `NominalValue` zu spiegeln. Die Climate-Entität hält den geschriebenen Wert jetzt bis zu 90 Sekunden und löscht die Sperre, sobald der DSS den neuen Wert bestätigt (innerhalb von 0,4 °C).

### v4.2.9 (2026-11-22) — Licht-Poll-Fix: Inaktiv-Status aus Poll schaltet Lichter nicht mehr aus

- **Zonenlichter schalten nach einem Szenenaufruf nicht mehr auf Aus.** Bei einigen Installationen mit Firmware 1.19.13 und `callScene(force=true)` meldet die dSS `zone.N.light=inactive`, obwohl die Zone physisch leuchtet. Die Integration ignoriert jetzt `inactive` aus dem `/usr/states`-Poll vollstaendig -- nur die positive `active`-Bestaetigung wird noch weitergegeben. Echte Aus-Uebergaenge kommen immer als Live-`stateChange`-Event und sind nicht betroffen. Dies stellt das Verhalten von v4.2.7-beta2 wieder her, das versehentlich nicht in die stabilen Releases aufgenommen wurde (Issue #63, Regression seit v4.2.6).

### v4.2.8 (2026-11-22) — Upgrade-Hinweis in Home Assistant

- **In-HA-Benachrichtigung für nicht lizenzierte Benutzer.** Benutzer ohne Pro-Lizenzschluessel sehen jetzt eine persistente Benachrichtigung in Home Assistant (Einstellungen > Benachrichtigungen), die auf wooniot.nl/pro verweist. Die Benachrichtigung erscheint einmal pro Sitzung und nur wenn der Server einen Hinweis zurückgibt — bestehende lizenzierte Benutzer sind nicht betroffen.

### v4.2.7 (2026-11-19) — Zonenbeleuchtung Helligkeitsfix

- **Zonenlichter schalten nach einem Helligkeitsbefehl nicht mehr auf Aus.** Wenn ein Zonenlicht ueber den Helligkeitsregler eingeschaltet wurde, kehrte der Status kurz auf "Aus" zurueck, bevor der naechste Zyklus ihn korrigierte. Der Status wird jetzt direkt aus dem `turn_on`-Aufruf gesetzt. Fix von Kay Moosmann (PR #60).

### v4.2.6 (2026-11-10) — Licht nach „Alles aus", stabile User States, bereit für HA 2026.11

- **Licht folgt einem globalen „Alles aus".** Ein „Alles aus" aus der dSS-App, über Alexa oder eine Anwesenheitsszene ließ Lichter in Home Assistant eingeschaltet. Der Lichtzustand pro Raum aktualisiert jetzt die Licht-Entität, live und nach einem Neustart oder Reload (Issue #53).
- **Klima bereit für HA 2026.11.** Die Klima-Entität liefert die neuen `native_*`-Temperatureigenschaften neben den alten Namen; die Deprecation-Warnungen sind weg und sie funktioniert auch nach HA 2027.11.
- **User States behalten ihren Entitätstyp.** Ein User State des dSS wechselt beim Neustart nicht mehr zwischen sensor und binary_sensor, was eine zweite Entität erzeugte und die alte als nicht verfügbar zurückließ. Vorhandene Duplikate und verwaiste Einträge werden beim nächsten Start automatisch bereinigt.
- **Keine doppelten Umgebungszustände.** Tag/Nacht, Dämmerung, Tageslicht und Urlaub gibt es nur noch einmal, als feste Binärsensoren.

Gemeldet von René van der Gaag und getestet in den Pre-Releases v4.2.6-beta1 bis beta5.

### v4.2.5 (2026-10-23) — Schnellerer Start, leichtere Bus-Last, zuverlässige Lüftung und Joker-Status

- **Start in Sekunden statt Minuten.** Werteabfragen laufen im Hintergrund, Szenen- und Zonen-Seeds werden parallel geladen, und das Setup hat ein Zeitlimit mit Wiederholung, sodass ein langsamer dSS nicht mehr die gesamte Integration aufhält.
- **Deutlich weniger Verkehr auf dem dS485-Bus.** Die Sicherheitsabfrage läuft jetzt in einem festen absoluten Intervall, dauerhaft abweichende Aktoren dürfen mit halber Rate geprüft werden, und die doppelte Leseoperation bei der Lüftung entfällt. Im Feld gemessen: von rund 1000 Anfragen pro Stunde auf 100 bis 250.
- **Wohnraumlüftung (SW-UMR200) folgt dem dSS zuverlässig.** Gezielte, ereignisgesteuerte Abfrage bei `callScene`, Wohnungs-Events auf dS-Gruppe 64, tote Offsets sofort gesperrt und über Neustarts hinweg gemerkt, und ruhende Einheiten übersprungen, ohne die abweichenden zu verlieren.
- **Joker-Aktoren: selbstkorrigierender Status.** Eine Laufzeit-Gegenprüfung korrigiert einen Aktor, der "ein" meldet, während sein Ausgang auf null steht - das konnte nach einem Neustart des dSS vorkommen.
- **Bessere Diagnose.** Zeitmessung pro Schritt im Zyklus und dS485-Busfehler pro Zyklus auf DEBUG, und Abweichungen in einer Zeile zusammengefasst statt in einer langen Liste.

Im Feld getestet von René van der Gaag über achtzehn Vorabversionen; die letzte Nacht lief sauber.

### v4.2.4 (2026-10-20) — Korrekte Version in der Telemetrie

- Der tägliche anonyme Ping nutzte eine handgepflegte Konstante, die seit August auf 4.1.9 stand, sodass fast die gesamte Flotte eine bedeutungslose Version meldete. Die Version stammt jetzt aus `manifest.json` - genau dem, was HACS installiert. Am Verhalten im Haus ändert sich nichts.

### v4.2.2 (2026-09-21) — Schnellere Bewegung/Anwesenheit, Home-Assistant-Deprecations behoben

- **Bewegung und Anwesenheit reagieren nahezu sofort.** Binäre Geräteeingänge (Bewegungs-, Anwesenheits- und Kontaktsensoren an Jokern, z. B. IC-BW-HS-300) werden jetzt über das dSS-Abonnement `deviceBinaryInputEvent` geliefert, statt auf die 5-Sekunden-Sicherheitsabfrage zu warten. Eine Automatisierung von Bewegung zu Licht wurde mit **~48 ms** gemessen, zuvor waren es 5 bis 7 Sekunden (Issue #39). Die Abfrage bleibt als Rückfallebene erhalten.
- **Klima: ausdrückliche Unterstützung für TURN_ON und TURN_OFF.** Der Zonenthermostat deklariert nun `ClimateEntityFeature.TURN_ON` und `TURN_OFF` und führt beide Aufrufe tatsächlich aus. Home Assistant entfernt die bisherige Übergangslösung, was erst Warnungen und später Fehler verursacht hätte.
- **Geräteregister: `via_device` durch `via_device_id` ersetzt.** Übergeordnete Geräte (Wohnung/dSS und Zone) werden einmalig beim Start aufgelöst und per Id übergeben. Damit entfällt die Deprecation-Warnung, und die Integration funktioniert auch in Home Assistant Core 2027.8.0 und später.

Alle drei Änderungen wurden von René van der Gaag in seiner laufenden Installation getestet und bestätigt.

### v4.2.1 (2026-08-30) — Wohnungslüftung, zuverlässiger Joker/SW-KL-Status, Luftfeuchtigkeit im Klima

- Zuverlässiger Status von Joker/SW-KL-Aktoren nach einem Neustart (Live-Abfrage pro Gerät statt des veralteten Sammel-Caches).
- Wohnungslüftung (SW-UMR200): automatische Erkennung in dS-Gruppe 64, Ein/Aus-Status und Stufe (%) je Ausgang sowie Bedienung.
- Relative Luftfeuchtigkeit direkt in der Klima-Entität (z. B. FTW06-Thermostat).
- Schalter für benutzerdefinierte Zustände schreiben nun korrekt in die dSS; weniger unnötiger dS485-Busverkehr; Robustheitskorrekturen für Klima und Zonen.

Hinweis: der zuverlässige SW-KL/Joker-Status und die SW-UMR200-Lüftungsfunktionen erfordern eine Pro-Lizenz.

### v4.2.0 (2026-08-18) — Joker-Aktorstatus und Schalter für eigene Zustände

- Joker-Aktoren mit zusätzlichem Eingang melden nun den richtigen Ein/Aus-Status: Relaisausgang und Binäreingang haben jeweils einen eigenen Platz statt eines gemeinsamen.
- Beschreibbare benutzerdefinierte Zustände erscheinen als Schalter und werden korrekt in die dSS geschrieben; schreibgeschützte Zustände werden nicht mehr als Schalter angezeigt.
- Sauberere Logs: ausführliche `[DS-DEBUG]`-Diagnostik auf Debug-Ebene, Joker-Divergenzwarnung nur noch einmal je Episode.

### v4.2.0-beta32 — Korrekte Dokumentation der dSS-Last

- **Vergleichstabelle der „Last auf dem dSS" korrigiert.** Die alte Tabelle nannte „~0,4 Anfragen/Min" und untertrieb damit den realen Wert. Sie unterscheidet nun **dS485-Bus-Lesezugriffe** (bleiben im Leerlauf — das ist die für die Metering-Integrität entscheidende Last) von **cache-bedienten dSS-Web-API-Aufrufen** (~25-35/Min auf einer laufenden Installation: der 5-s-Geräte-Poll, der 30-s-Zyklus und der Event-Long-Poll). Nur Dokumentation — keine funktionale Änderung. Dank an René van der Gaag für den Hinweis auf die Abweichung gegenüber seiner Live-Installation.

### v4.1.4 (25.06.2026) — Regelwert-Sensor (Kühl-/Heizanforderung aus dem DS)

- **Neuer Sensor „Regelwert" je Klimazone**: zeigt die Ansteuerung der DS-Temperaturregelung als vorzeichenbehafteten Wert — **negativ = Kühlanforderung, positiv = Heizanforderung** (Betrag = Intensität). Funktioniert auch im Kühlmodus, wo ein Sollwert fehlt. Der Wert wird jetzt auch aus dem zonenweisen Temperaturregelungs-Status gelesen (nicht nur der Apartment-Abfrage), und der Sensor wird immer für Zonen mit Temperaturregelung erstellt.

### v4.1.3 (25.06.2026) — Joker-Schalter: korrekter Status nach dem Start

- **Joker-Aktoren als Schalter**: der Status direkt nach dem Start der Integration ist jetzt korrekt. Bisher konnte ein Aktor kurz nach dem Start fälschlich als „ein" erscheinen, weil der Anfangsstatus aus einem unzuverlässigen Strukturfeld stammte; er wird nun aus dem tatsächlichen Ausgangsstatus abgeleitet (dieselbe Quelle wie die Status-Abfrage). Ergänzung zu v4.1.2.

### v4.1.2 (25.06.2026) — Joker-Schalter folgen externen Änderungen

- **Joker-Aktoren als Schalter (SW-ZWS200, SW-SSL200 usw.)**: eine Ein/Aus-Änderung, die ausserhalb von Home Assistant erfolgt (über die Digital-Strom-App oder einen physischen Schalter), wird jetzt korrekt in HA angezeigt. Bisher wurde der Status nur bei Bedienung über die Integration selbst aktualisiert; externe Änderungen wurden übersehen, weil die Status-Abfrage nur Binäreingänge las und reine Ausgangs-Aktoren übersprang. Der Status wird nun auch aus dem Ausgangsstatus aktualisiert, über dieselbe gecachte dSS-Abfrage — also ohne zusätzliche dS485-Buslast.

### v4.1.1 (25.06.2026) — Temperatur & Sollwert zuverlässig nach Umschaltung

- **Gemessene Temperatur und Sollwert bleiben verfügbar** — bisher konnten die gemessene Temperatur und der Sollwert einer Klimazone nach einer Heiz-/Kühl-Umschaltung oder einem Neustart auf „unbekannt" fallen, bis der Thanos-Thermostat selbst einen neuen Wert sendete. Die Integration liest diese Werte jetzt aus allen Poll-Quellen (zonenweiser Temperaturregelungs-Status, Apartment-Sensorabfrage und die Geräte-Temperatursensoren der Zone) und nicht mehr nur aus gepushten Events. Die Climate-Entität und die Temperatursensoren zeigen dadurch sofort wieder einen Wert.

### v4.1.0 (23.06.2026) — Robust gegen Firmware-Updates

- **Automatische erneute Authentifizierung** — wird das dSS-App-Token ungültig (häufig nach einem dSS-Firmware-Update), zeigt Home Assistant nun eine Meldung *"Erneute Authentifizierung erforderlich"*, statt die Einrichtung stillschweigend fehlschlagen zu lassen. Das Genehmigen eines neuen Tokens behält Eintrag, Pro-Lizenz und alle Entitäten — kein Löschen und erneutes Koppeln nötig.
- **Verbindungsfehler werden erneut versucht** — ein vorübergehender Verbindungsfehler löst nun `ConfigEntryNotReady` aus (HA versucht es automatisch erneut), statt dauerhaft fehlzuschlagen.
- **Periodische Pro-Lizenzprüfung** — die Lizenz wird alle 6 Stunden neu validiert, sodass eine serverseitige Neubindung (nach einem Firmware-ID-Wechsel) ohne HA-Neustart erkannt wird; eine Free⇄Pro-Änderung lädt den Eintrag automatisch neu.
- **Reparatur-Hinweis "Pro-Lizenz inaktiv"** — ist ein Pro-Schlüssel konfiguriert, validiert aber nicht mehr, wird eine klare Meldung angezeigt (verschwindet, sobald wieder gültig), sodass verschwundene Pro-Funktionen nicht mehr stillschweigend sind.
- **README** — Abschnitt "Nach einem dSS-Firmware-Update (1.19.13)" mit Hinweisen hinzugefügt (feste IP empfohlen, Reauth, serverseitige Lizenz-Neubindung).

### v4.0.2 (19.06.2026) — dSM12-Messung unterstützt

- **dSM12 in die Stromkreis-Messung aufgenommen** — dSM12-Zähler liefern jetzt Leistung (W) und kumulierte Energie (Wh), genau wie dSM20/dSM25. Nur der End-of-Life-dSM11 wird übersprungen. Frühere Versionen schlossen dSM12 aus; dies wurde auf einer reinen dSM12-Installation verifiziert. Die zuvor auftretende Energie-Verfälschung kam von `getSensorValue2`-Bus-Starvation, die separat behoben ist (Geräte-Leistung ist event-only), sodass die dSM12-Messung sicher ist.

### v4.0.0 (12.06.2026) — Systemszenen, robuste Messung & Umgebungszustände

- **Systemalarmszenen als Schalter** — Feuer/Brand und Alarm 1-4 erhalten jetzt einen Schalter (neben dem schreibgeschützten Status-Binärsensor), der die Szene über `apartment/callScene` auslöst. Jeder Schalter liest den echten dSS-Zustand zurück und kehrt von selbst auf Aus zurück, wenn der dSS die Szene ignoriert.
- **Umgebungszustände (Kostenlos)** — Tag/Nacht, Dämmerung, Tageslicht und Urlaub als schreibgeschützte Binärsensoren.
- **Bewegung pro Zone + Störung/Wartung (Pro)** — Bewegungs-Binärsensoren pro Zone sowie aggregierte Störungs- und Wartungs-Diagnose.
- **Wetterdienst (Pro)** — stationslose Außentemperatur und Sonnenstand aus dem dSS-Wetterdienst.
- **Messung überarbeitet** — Sensoren für Geräte-Leistung (W) und -Energie (Wh) wurden entfernt: ihr Pollen hungerte den dSM-Messcontroller aus und verfälschte die dSM-Energiewerte. Leistung und Energie werden jetzt nur noch auf dSM-(Stromkreis-)Ebene gelesen; Geräte-Leistung ist eventgesteuert, wird nie gepollt.
- **Zuverlässigkeit** — Rekonfiguration bei IP-Wechsel + DHCP-Erkennung, schnellerer nicht-blockierender Start und eine gehärtete Ereignisschleife (ein fehlerhaftes Ereignis kann die Schleife nicht mehr stoppen).

### v2.9.0 (29.03.2026)
- **Vollständige i18n** — alle Entitätsnamen jetzt über das native Home Assistant Übersetzungssystem übersetzbar
- **Deutsche Übersetzung** — vollständige DE-Übersetzung für alle Entitäten, Konfigurationsflow und Optionen
- **Niederländische Übersetzung** — vollständige NL-Übersetzung für alle Entitäten
- Übersetzt: Sensoren, Lichter, Beschattung, Klima, Schalter, Anwesenheitsmodus (mit Statuswerten), Binärsensoren, Szenen (einschließlich Bereichsszenen)
- **Breaking Change**: Anwesenheitsmodus-Optionen von Anzeigenamen (`"Present"`, `"Absent"`) zu internen Schlüsseln (`"present"`, `"absent"`) geändert. Automatisierungen mit `select.select_option` entsprechend aktualisieren.

### v2.8.7 (24.03.2026)
- **Binärsensor Debug-Logging** — verbessertes Diagnose-Logging für Joker-Binärsensoren

### v2.8.6 (20.03.2026)
- **Binärsensor-Fix** — Kontaktsensoren (Türen, Fenster, UMR, EnOcean) melden jetzt den korrekten Offen/Geschlossen-Status
- **Schnelles Binär-Polling** — separater 5-Sekunden-Polling-Zyklus für Kontakt-/Tür-/Fenstersensoren (vorher 30s)
- **Korrekte API** — verwendet `apartment/getDevices` für Binäreingang-Status (zuverlässig über alle dSS-Firmware-Versionen)
- **Polaritäts-Fix** — Kontaktsensoren korrekt invertiert (dSS "aktiv"=geschlossen, HA an=offen). Bewegung/Anwesenheit unverändert.
- **Bereichsszenen** (Pro) — Unterstützung für Szenen 6-9, 10-14, 20-24, 30-34, 40-44
- **Dynamische Szenenerkennung** (Pro) — erstellt automatisch Entitäten für alle erreichbaren und benannten Szenen aus dem dSS

### v2.8.0 (17.03.2026)
- **Kühlmodus-Erkennung via Event** — verwendet `heating_system_mode` stateChange-Event (active=Heizung, inactive=Kühlung) als primäre Erkennungsmethode
- Wenn dSS auf Kühlung umschaltet, liefert die Heizungs-API nur `{ControlMode: 0}` ohne Kühlindikator — das eigentliche Signal ist das Apartment-Level-Event
- Kühlprüfung läuft vor der Aus-Erkennung in `hvac_mode` und `hvac_action`
- Passive Kühlung dokumentiert (siehe Hinweise zur Klimasteuerung)

### v2.4.0 (13.03.2026)
- **Energieüberwachung pro Stromkreis (dSM)** in die kostenlose Stufe verschoben — jeder dSM-Zähler als eigenes Gerät mit Leistungssensor
- **Sensor-Zuverlässigkeit** — dSS Zone-API für vorskalierte Werte, alle manuelle Bus-Kodierung entfernt
- Automatische dSM-Filterung (virtuelle Controller ausgeschlossen)
- Sensorwerte stimmen jetzt immer exakt mit dem dSS überein, unabhängig vom Gerätetyp

### v2.2.0 (11.03.2026)
- **Kostenlos/Pro-Stufen-Aufteilung** mit Lizenzschlüsselsystem ([wooniot.nl/pro](https://wooniot.nl/pro))
- **Individuelle Joker-Schalter** — Einzelgerätesteuerung mit Namen aus dem dS Konfigurator
- **Joker-Binärsensoren** — Kontakt-, Rauch-, Türsensoren mit automatischer Geräteklassenerkennung
- **Gerätesensoren** — Ulux CO2, Helligkeit, Temperatur, Feuchtigkeit als einzelne Entitäten
- **Klimasteuerung** (Pro) — Zieltemperatur, Voreinstellungen, Heiz- und Kühlerkennung
- **Außenwettersensoren** (Pro) — Temperatur, Feuchtigkeit, Helligkeit, Wind, Luftdruck, Regen
- **Szenenerkennung** mit benutzerdefinierten Namen aus dem dS Konfigurator
- Temperatur für Räume ohne Heizung (aus allen verfügbaren Quellen)

### v1.0.0 (10.03.2026)
- Erstveröffentlichung: zonenbasierte Beleuchtung, Beschattung, Szenen, Temperatursensoren, Energieüberwachung
- Eventgesteuerte Architektur mit Echtzeit-Status-Updates
- Lokale und Cloud-Verbindung

## Datenschutz & Telemetrie

Telemetrie ist **standardmäßig eingeschaltet** und kann jederzeit ausgeschaltet werden.

**Ausschalten:** **Einstellungen > Geräte & Dienste > Digital Strom Smart > Konfigurieren** und *Anonyme Nutzungsstatistiken senden* deaktivieren. Die Integration lädt beim Speichern neu; ab dann wird nichts mehr gesendet, auch nicht nach einem Neustart. Option wieder aktivieren, um fortzufahren.

**Solange eingeschaltet**, sendet die Integration beim Start und danach alle 24 Stunden einen HTTPS-POST an `https://ha-ds.internetist.nl/ha-ds/ping` (bis zu 3 Versuche pro Ping, falls der Server nicht erreichbar ist). Das TLS-Zertifikat wird über den gemeinsamen HTTP-Client von Home Assistant geprüft.

**Was mit der Antwort passiert:** Der Server kann einen Hinweistyp zurückgeben: `trial` (keine Lizenz für diesen dSS bekannt) oder `upgrade` (die Pro-Testphase ist abgelaufen). Bei einem bekannten Typ zeigt Home Assistant pro Typ einmal pro Sitzung eine Benachrichtigung mit einem festen Text aus der Integration selbst (Englisch, Niederländisch oder Deutsch, je nach HA-Sprache) und einem Link zu https://wooniot.nl/pro. Texte und Links vom Server werden nie angezeigt; unbekannte Typen werden ignoriert.

**Was gesendet wird:**

| Feld | Wert | Personenbezogen? |
|------|------|------------------|
| `v` | Integrationsversion | Nein |
| `ha` | Home-Assistant-Version | Nein |
| `zones` | Anzahl der Zonen (Ganzzahl) | Nein |
| `devices` | Anzahl der Geräte (Ganzzahl) | Nein |
| `dss_id` | Erste 8 Zeichen der dSS-Machine-ID | Pseudonym |
| `pro` | Pro-Lizenz aktiv (true/false) | Nein |

Der empfangende Server ist `ha-ds.internetist.nl` (betrieben von Woon IoT BV, gehostet in der EU). Ihre IP-Adresse wird technisch als Teil jeder HTTP-Anfrage empfangen. Es werden keine Daten verkauft oder an Dritte weitergegeben. Details: [wooniot.nl/privacy](https://www.wooniot.nl/privacy)

**Getrennt von der Telemetrie: Pro-Lizenzprüfung.** Nur wenn Sie einen Pro-Lizenzschlüssel eingeben, prüft die Integration ihn beim Einrichten und alle 6 Stunden über `https://ha-ds.internetist.nl/ha-ds/license` und sendet dabei den Schlüssel und die ersten 8 Zeichen der dSS-Machine-ID. Ohne Schlüssel erfolgt keine Lizenzanfrage.

## Cyber Resilience Act (EU 2024/2847)

Diese Integration ist als Produkt mit digitalen Elementen registriert und verfügt über eine
veröffentlichte Compliance-Akte. Der Status unten ist live — ein Klick zeigt den tatsächlichen
Stand, kein von uns selbst eingefärbtes Bild.

[![CRA status](https://dev.cra-portal.eu/api/dossiers/verify/21/badge.svg)](https://dev.cra-portal.eu/verify.html?p=21)

**Selbst prüfen:** [https://dev.cra-portal.eu/verify.html?p=21](https://dev.cra-portal.eu/verify.html?p=21)

| Bestandteil | Status |
|-------------|--------|
| EU-Konformitätserklärung | Veröffentlicht |
| Richtlinie zur Meldung von Schwachstellen | Veröffentlicht |
| Technische Dokumentation (Anhang VII) | Veröffentlicht |
| Risikobewertung | Vier Bereiche: Zugriff, Vertraulichkeit, Lieferkette, sichere Updates |
| Software-Stückliste (CycloneDX) | Veröffentlicht |

**Warum dies gilt.** Die Ausnahme für freie und quelloffene Software greift nicht für Software,
die im Rahmen einer Geschäftstätigkeit angeboten wird. Da diese Integration auch mit einer
kostenpflichtigen Pro-Lizenz verkauft wird, fällt sie in den Anwendungsbereich — und so behandeln
wir sie.

**Eine Schwachstelle melden.** Schreiben Sie an **security@wooniot.nl**. Wir bestätigen den
Eingang innerhalb von 72 Stunden und teilen innerhalb von zehn Werktagen mit, ob wir den Befund
bestätigen. Aktiv ausgenutzte Schwachstellen und schwerwiegende Vorfälle melden wir gemäß
Artikel 14 an die Behörden; dieser gilt ab dem **11. September 2026**. Die vollständige Richtlinie
finden Sie in der oben verlinkten Akte.

## Über uns

Entwickelt von **[Woon IoT BV](https://wooniot.nl)** — professionelle Digital Strom Installateure und Smart-Home-Spezialisten aus den Niederlanden.

- Website: [wooniot.nl](https://wooniot.nl)
- Pro-Lizenz: [wooniot.nl/pro](https://wooniot.nl/pro)
- Probleme melden: [GitHub Issues](https://github.com/wooniot/ha-digitalstrom-smart/issues)
- Lizenz: MIT
