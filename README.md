# 7zturbo

Terminal-Oberfläche (TUI) zum Packen von Dateien und Ordnern auf **allen CPU-Kernen**.
Dateien werden im eingebauten Browser mit der Leertaste markiert, Format und Stufe
per Taste gewählt, und los geht's. Kein Tippen von Pfaden nötig.

Läuft auf jedem Linux mit **Python 3.8+**, ausschließlich mit der Standardbibliothek.

```bash
python3 turbo7z.py            # startet im aktuellen Ordner
python3 turbo7z.py /pfad      # startet in /pfad
```

## Bedienung

| Taste | Funktion |
|---|---|
| ↑ ↓ / Bild↑ Bild↓ | bewegen |
| Leertaste | markieren / abwählen (auch über mehrere Ordner hinweg) |
| ⏎ / → | Ordner öffnen |
| ← / ⌫ | zurück |
| a / u | alle im Ordner markieren / alles abwählen |
| . | versteckte Dateien ein/aus |
| f / F | Format vor / zurück |
| s / S (oder + / −) | Stufe höher / niedriger |
| t / T | Threads mehr / weniger |
| o | Ziel ändern (Standard: automatisch, nichts wird überschrieben) |
| i | offizielles 7-Zip laden, falls keins installiert ist |
| p / F5 | **packen** |
| c | Packen abbrechen (halbes Archiv wird gelöscht) |
| q | beenden |

Während des Packens zeigt die TUI Fortschritt, aktuelle Datei, Tempo, Restzeit,
Archivgröße und die CPU-Auslastung aller Kerne.

## Formate

Für jedes Format nimmt das Tool automatisch den schnellsten installierten Packer,
bevorzugt einen, der alle Kerne nutzt:

| Format | Packer (bester zuerst) |
|---|---|
| 7z, zip | 7zz / 7z / 7za |
| tar.zst | zstd -T · eingebaut (Python 3.14+) |
| tar.xz | 7zz · xz -T · eingebaut (lzma) |
| tar.gz | pigz · **eingebaut (zlib, alle Kerne)** · gzip |
| tar.bz2 | lbzip2 · pbzip2 · 7zz · eingebaut (bz2) · bzip2 |
| tar.lz4 | lz4 -T |
| tar.lz | plzip · lzip |
| tar | tar |

Fehlen Mehrkern-Packer wie `pigz` oder `lbzip2`, springt ein **eingebauter
Mehrkern-Packer** ein: Der Datenstrom wird in Blöcke geteilt, die Blöcke werden
parallel gepackt und als gültige Mehrteil-Datei aneinandergehängt (gzip-Member,
bzip2-/xz-Streams, zstd-Frames). Jedes normale `gzip -d`, `bzip2 -d`, `xz -d`
oder `zstd -d` kann sie entpacken.

Ist kein 7-Zip installiert, lädt Taste **i** nach Rückfrage das neueste offizielle,
statisch gelinkte `7zz` von 7-zip.org für die eigene CPU (x64, x86, arm64, arm)
nach `~/.local/bin`.

Die nutzbaren Kerne werden über `sched_getaffinity` und cgroup-Limits ermittelt,
funktionieren also auch mit `taskset` und in Containern.

## Stufen

| Stufe | 7z/zip | zstd | xz | gz/bz2 | lz4 |
|---|---|---|---|---|---|
| Speichern | -mx0 | --fast=4 | -0 | -1 | --fast=8 |
| **Turbo** (Standard) | -mx1 | -1 | -1 | -1 | -1 |
| Schnell | -mx3 | -3 | -3 | -3 | -3 |
| Normal | -mx5 | -9 | -6 | -6 | -6 |
| Maximum | -mx7 | -15 | -8 | -8 | -9 |
| Ultra | -mx9 | -19 | -9 | -9 | -12 |

## Tipps für maximales Tempo

- **tar.zst + Turbo** ist meist um ein Vielfaches schneller als 7z und packt fast so klein.
- Schon gepackte Daten (ZIP, JPG, MP4, PDF …) werden kaum kleiner, dafür reicht Turbo oder Speichern.
- Quelle und Ziel auf **verschiedene Laufwerke** legen.
- USB-Platten an einen **USB-3/USB-C-Port** hängen: USB 2.0 schafft nur ~35–40 MB/s.
- Auf exFAT-Laufwerken mit vielen kleinen Dateien ist das Einlesen der Ordner der Engpass
  (der Kernel-Treiber liest nur nacheinander). Build-Ordner wie `node_modules/` oder `target/` vorher weglassen.
- Laptops auf Akku drosseln die CPU: Netzteil anschließen oder `powerprofilesctl set performance`.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
