# Camper Door Organizer Generator — OrcaSlicer Plugin

Native **OrcaSlicer / OrcaMCP 2.5+ Python Pages Plugin** that embeds the interactive **3D Parametric Camper Door Organizer Studio** ([n0w3-camper.pages.dev](https://n0w3-camper.pages.dev)) directly inside OrcaSlicer — and sends generated `.stl` models straight onto the active build plate with one click.

> **Orca Cloud Plugin Hub:** [Camper Door Organizer Generator](https://cloud.orcaslicer.com/app/plugins/shared-plugins/3007fa3d-a9aa-4009-b229-4212c742b6d5)

## Features (v1.2.0)

- **33 Modular Camper Add-ons + Fit Gauges:** Design custom hooks, 12° angled driver/passenger mounts, cup holders, trash bins, trays, and organizer modules for Fiat Ducato / Citroën Jumper / Peugeot Boxer / Opel Movano (X250 / X290) and compatible camper doors.
- **One-Click "Set to Prepare Plate" Button:** Prominent orange CTA in the top bar exports your entire configured set (hook + fit gauge + all selected modules), safely extracts every STL from the set ZIP, and drops all parts straight onto your active **Prepare** build plate in a single click.
- **Interactive First-Start Quick Tour (DE/EN):** 4-step guided walkthrough on first launch (plus a `? Tour` button to replay anytime).
- **Zero-F5 Permission Auto-Retry Loader:** Smoothly waits for OrcaSlicer's initial permission prompts and automatically loads the 3D Studio as soon as permissions are granted — no blank screen, no manual F5 needed.
- **Zero External Dependencies (`dependencies = []`):** Pure Python stdlib single-file PEP 723 plugin — activates instantly without `uv pip install`.
- **Upgrade-Safe Persistent Storage:** Uses `orca.host.plugin.storage()` so offline cache, generated `.stl` files, and `history.json` survive Orca Cloud Hub updates.
- **Built-in History Picker:** Quickly re-load any previously generated STL onto the plate from the top bar.
- **Offline-Ready Cache + Graceful Fallback:** Downloads and caches the Studio bundle from `https://n0w3-camper.pages.dev/` (strict HTTPS allowlist) and safely falls back to cache when offline.
- **DE / EN Auto-Detection:** Automatically adapts the top bar UI language to your system locale.

## Installation

### Option 1 — Orca Cloud Plugin Hub (Recommended)
1. Open **OrcaSlicer 2.5.0+** (or **OrcaMCP**).
2. Open the **Plugin Hub** and search for **Camper Door Organizer Generator** (or visit the [Plugin Hub listing](https://cloud.orcaslicer.com/app/plugins/shared-plugins/3007fa3d-a9aa-4009-b229-4212c742b6d5)).
3. Subscribe / Install and restart or reload plugins.

### Option 2 — Manual Local Installation
Copy `camper_door_organizer_any.py` as the **sole `.py` file** inside a dedicated subfolder of your Orca plugins directory:

- **Windows (OrcaSlicer):** `%APPDATA%\OrcaSlicer\orca_plugins\camper_door_organizer\camper_door_organizer_any.py`
- **Windows (OrcaMCP):** `%APPDATA%\OrcaMCP\orca_plugins\camper_door_organizer\camper_door_organizer_any.py`
- **macOS:** `~/Library/Application Support/OrcaSlicer/orca_plugins/camper_door_organizer/camper_door_organizer_any.py`
- **Linux:** `~/.config/OrcaSlicer/orca_plugins/camper_door_organizer/camper_door_organizer_any.py`

## Security & Architecture

- Strict HTTPS host allowlist (`n0w3-camper.pages.dev` only, verified across redirects).
- Localhost-only (`127.0.0.1:<ephemeral_port>`) bridge server to work around Windows WebView2's 2 MB `NavigateToString` limit for the ~10 MB 3D Studio bundle.
- Atomic file writes and path-traversal guards on all exported `.stl` / `.3mf` filenames.

## Changelog

### v1.2.0
- Fixed blank/error screen after OrcaSlicer's initial permission dialogs via `/api/prepare` readiness polling + smooth auto-retry loading overlay (no manual F5 required).
- Added prominent orange **"Set auf Druckplatte / Send Set to Plate"** button (`POST /api/load_set`) that exports the full configured set ZIP, safely extracts all STLs, and loads the entire set directly onto the active **Prepare** build plate in one click.
- Added interactive 4-step **First-Start Quick Tour** (DE/EN) with replayable `? Tour` button.

### v1.1.0
- Added upgrade-safe persistent storage via `orca.host.plugin.storage()`.
- Added persistent History dropdown + Load button in the top bar.
- Added graceful offline fallback on manual Update (`POST /api/refresh`).
- Added in-studio floating toast notifications and 800 ms export debounce.
- Added automatic DE / EN top-bar localization.

### v1.0.0
- Initial Orca Cloud Plugin Hub release.

## Author

Created by **noweheere / n0w3** — [n0w3-camper.pages.dev](https://n0w3-camper.pages.dev)

## License

MIT License — see [LICENSE](LICENSE).
