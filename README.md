# Campus Energy Copilot

**Human-in-the-Loop, ASHRAE 140-Verified Building Energy Simulation Platform**

[![Python 3.12 stdlib](https://img.shields.io/badge/Python-3.12%20stdlib%20(zero%20pip%20deps)-blue.svg)](https://www.python.org/)
[![EnergyPlus 24.1+](https://img.shields.io/badge/EnergyPlus-24.1%20%7C%2025.x%20%7C%2026.x-teal.svg)](https://energyplus.net/)
[![ASHRAE 140-2020](https://img.shields.io/badge/ASHRAE%20140--2020-Addendum%20b%20Verified-brightgreen.svg)](#physics-verification-ashrae-standard-140-2020-addendum-b)
[![License: MIT](https://img.shields.io/badge/License-MIT-lightgrey.svg)](LICENSE)

> **Repository:** [https://github.com/tareqbeik22/campus-energy-copilot](https://github.com/tareqbeik22/campus-energy-copilot)
>
> *Note: The web interface opens in **English** by default with one-click switching to **Arabic** (`?lang=ar` or the top-bar language toggle).*

---

## Why This Platform? (Human-Machine Coordination Perspective)

Building energy simulation tools frequently suffer from a **socio-technical coordination gap** between human decision-makers and automated modeling engines: silent defaults, opaque solver errors, unverified AI-assisted inputs, and non-reproducible runs undermine trust in simulation outcomes.

**Campus Energy Copilot** is engineered around four principles of **human-in-the-loop governance**:

1. **Review-Before-Run Governance** — Structured building specifications (JSON, PDF-extracted drafts, or gbXML imports) are parsed and presented to the user alongside analytical sanity checks *before* EnergyPlus is invoked. Execution requires an explicit second human action.
2. **Explicit Assumption Provenance** — Every parameter records its source (`user_input` vs `platform_default`), preventing hidden template assumptions from silently distorting engineering or research decisions.
3. **Deterministic Guardrails (`S01–S11`) & Zero-Hallucination Diagnostics** — Automated post-run checks catch silent modeling errors (e.g., weather-site coordinate mismatch, envelope/thermal-mass anomalies, missing loads, unphysical ratios), and EnergyPlus `eplusout.err` diagnostics are explained deterministically—decoupled from any optional LLM workflow.
4. **Portable Reproducibility Bundles** — Every completed simulation can export an inspection bundle containing the generated IDF, weather file, inputs, provenance metadata, summary metrics, and verification checks so another researcher can independently audit or replay the run.

---

## Key Capabilities

- **Parametric Single-Zone Modeling** — Generate and simulate rectangular thermal zones with multi-story handling (Ground / Middle / Top zone splitting with adiabatic inter-floor boundaries), custom layered constructions, detailed glazing (`WindowMaterial:Glazing` / `WindowMaterial:Gas`), overhangs, and setbacks.
- **Multi-Zone gbXML Import & Inspection** — Parse Revit/BIM-exported gbXML models including IP-to-SI conversion, full `<Material>` thermal mass layers, reversed asymmetric interior partitions, detailed glazing assemblies, and thermal-zone load summaries.
- **Annual Analysis & HVAC Comparison** — Run annual energy breakdowns, compare HVAC system configurations, and inspect hourly CSV outputs and structured HTML reports.
- **What-If Sensitivity & Efficiency Lab** — Evaluate bundled efficiency packages or single-parameter sweeps (setpoints, SHGC, overhangs, orientation, wall/roof R-values) using the active climate file.
- **Controlled CSV Calibration** — Validate time-series completeness before executing EnergyPlus (catching missing timestamps without launching the solver), record input fingerprints, and run synthetic reference-box calibration.
- **Per-Zone Inspector & Editor (`ZONE-01`)** — Inspect area, volume, and floor per zone (or click any room directly in the 3D viewer) and apply validated per-zone overrides (`heating_setpoint_C`, `cooling_setpoint_C`, LPD, EPD, occupants, infiltration) across `ideal_loads`, `ptac_split`, and `packaged_vav` systems with full provenance and HTML-report transparency.
- **Streamlined Icon-Launcher Dashboard (`UI-01` / `UI-02`)** — All six modules start neatly collapsed behind an icon grid with collapsible run-history drawers, a results counter badge, and a floating jump-to-result button.
- **Code Reference & Bilingual UX** — Includes Saudi Building Code (SBC 601/602) reference envelope checks and a full **English / Arabic (LTR/RTL)** browser interface.

---

## Physics Verification (ASHRAE Standard 140-2020 Addendum b)

All accuracy benchmarks run live against **EnergyPlus 24.1.0** using the official **NREL BESTEST-GSR weather file** (`data/weather/725650TYCST.epw`, verified via SHA-256) and official **ASHRAE 140-2020 Addendum b acceptance limits** (`data/ashrae140_addendum_b_limits.csv`, Tables A3-1 to A3-4).

| Generator / Suite | Status | Case 600 Heating / Cooling (MWh) | Case 900 Heating / Cooling (MWh) | Notes |
| --- | :---: | :---: | :---: | --- |
| Annual Lab (`generate_lab_idf`) | **12/12 PASS** | `4.300` / `6.019` | `1.662` / `2.510` | Student single-/multi-zone parametric generator |
| Multi-Zone gbXML (`generate_multizone_idf`) | **16/16 PASS** | `4.305` / `6.008` | `1.668` / `2.508` | Student gbXML import generator (with reversed partitions & real thermal mass) |
| Unified Benchmark Suite (`ashrae140_benchmark.py`) | **17/17 PASS** | Matches reference engine | Matches reference engine | Includes `annual_lab` (4/4), `multizone` (4/4), `reference_engine` (8/8), and `multizone_parity` (1/1) |

See [VERIFICATION_MATRIX.md](VERIFICATION_MATRIX.md) for the complete regression, audit, and acceptance-test history.

> **Scope & Honesty Note:** Passing ASHRAE 140-2020 validates the simulation engine pathways and modeling generators against standardized analytical/comparative test cases. It does not claim blind validation against a metered real-world building without site-specific calibration.

---

## Software Architecture & Engineering Rigor

- **Zero External Python Dependencies:** Built entirely on the **Python 3.12 standard library** (`http.server`, `sqlite3`, `xml.etree.ElementTree`, `hashlib`, `zipfile`, `unittest`, etc.) — no fragile `pip` dependency tree.
- **Automated Test Suite:** `150` automated tests (`150/150 PASS`) spanning unit tests, contract checks, silent-error guardrails (`S01–S11`), per-zone override tests, security/header checks, and live EnergyPlus 24.1.0 ASHRAE 140 accuracy tests.
- **Version-Agnostic EnergyPlus Wrapper:** Supports EnergyPlus `24.x`, `25.x`, and `26.x` (version auto-detection and configurable Docker build args).
- **Cloud-Ready Multi-Session Web Server:** Runs as a non-root container on port `7860` with concurrency limits (`CEC_MAX_CONCURRENT`), session isolation (`CEC_WORK_DIR`), and a `/health` endpoint.
- **Optional LLM Integration:** Works **100% locally and deterministically** without any API key. If `GEMINI_API_KEY` is provided in the environment, optional PDF draft extraction is enabled while preserving full human review before simulation.

```text
campus-energy-copilot/
├── python/                  # Zero-dependency backend, IDF generators, gbXML parser, guardrails & HTTP server
├── web/                     # Bilingual (EN/AR) single-page interface with interactive 3D/2D SVG viewers
├── data/                    # Official EPW weather files (incl. 725650TYCST.epw), ASHRAE 140 limits, examples
├── tests/                   # 150 unit, guardrail, per-zone, integration & live ASHRAE 140 verification tests
├── Dockerfile               # Non-root Ubuntu 22.04 + EnergyPlus container (port 7860)
├── VERIFICATION_MATRIX.md   # Tracked verification & regression audit matrix
└── package_manifest.json    # SHA-256 integrity manifest for runtime files
```

---

## Quick Start

### Option 1: Docker (Recommended)

```bash
# Default build (EnergyPlus 24.1.0)
docker build -t campus-energy-copilot .

# Run locally
docker run --rm -p 7860:7860 campus-energy-copilot
```

Open `http://localhost:7860` in your browser (opens in English; append `?lang=ar` or use the header toggle for Arabic).

### Option 2: Local Python + EnergyPlus

Requires Python 3.12+ and EnergyPlus (`24.1.0` or newer on `PATH` or via `ENERGYPLUS_DIR`):

```bash
python python/web_server.py --host 127.0.0.1 --port 7860
```

Optional environment variables:
- `ENERGYPLUS_DIR` — Path to EnergyPlus installation directory.
- `PORT` — HTTP port (default: `7860`).
- `CEC_MAX_CONCURRENT` — Max concurrent EnergyPlus simulations (default: `2`).
- `GEMINI_API_KEY` — Optional key for AI-assisted PDF draft extraction.

### Option 3: Run the Automated Test Suite

```bash
python -B -m unittest discover -v -s tests
```

---

## Third-Party Data & License

- **Code License:** [MIT License](LICENSE) © 2026 Tarek Alhussain.
- **Bundled Weather Data:** The official ASHRAE 140 weather file `data/weather/725650TYCST.epw` is distributed under the NREL BESTEST-GSR license; see [`data/weather/725650TYCST.LICENSE.md`](data/weather/725650TYCST.LICENSE.md) for full attribution and license terms.
- **EnergyPlus:** Built to invoke [NREL EnergyPlus](https://energyplus.net/) (not bundled in git; installed automatically by the `Dockerfile`).
