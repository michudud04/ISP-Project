# Agrivoltaic farm — intelligent decision support

An intelligent system that helps the different stakeholders of an agrivoltaic farm (farmer /
agronomist, PV operator, researchers, landowner) understand and manage the trade-off between
crop production and solar energy on the same land.

Current status: **data ingestion, quality control, exploratory analysis**, and a first
**tracker-positioning model based on decision trees**. See
[reports/eda_summary.md](reports/eda_summary.md) for what the data shows and
[reports/tracker_model_summary.md](reports/tracker_model_summary.md) for the tracker model.

## Project layout

```
├── data/
│   ├── raw/grafana_export_2026-09-24/   original Grafana CSV exports (never edited)
│   ├── interim/                         scratch outputs (git-ignored)
│   ├── processed/                       cleaned parquet tables, rebuilt by scripts/make_dataset.py (git-ignored)
│   └── README.md                        data dictionary: sensors, naming, export quirks, QC rules
├── notebooks/
│   ├── 01_eda.ipynb                     exploratory data analysis
│   └── 02_tracker_decision_tree.ipynb   tracker simulator calibration + decision-tree controller
├── reports/
│   ├── eda_summary.md                   key findings of the EDA
│   ├── tracker_model_summary.md         tracker model: approach, validation, results, limits
│   ├── tracker_tree_rules.txt           the controller's decision rules (written by notebook 02)
│   └── figures/                         figures written by the notebooks
├── scripts/
│   └── make_dataset.py                  raw export -> data/processed/
├── src/agrivoltaics/
│   ├── config.py                        paths, timezone, plot codes
│   ├── data/                            Grafana parser, sensor catalog, QC rules, dataset builder
│   ├── features/                        derived indicators (DLI, plot means, daily aggregation)
│   ├── models/                          tracker_sim.py (light/energy simulator of tracker strategies),
│   │                                    tracker_tree.py (decision-tree tracker controller)
│   ├── stakeholders/                    role-specific decision logic and reports (not started)
│   └── viz/                             shared plotting style
├── tests/                               pytest suite for parsing, naming and QC
└── pyproject.toml
```

## Setup

Python 3.11+.

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (source .venv/bin/activate elsewhere)
pip install -e ".[dev]"
python -m ipykernel install --sys-prefix --name agrivoltaics --display-name "Python (agrivoltaics)"
```

## Workflow

```bash
python scripts/make_dataset.py    # parse + clean the raw export -> data/processed/ (~30 s)
pytest                            # parser / catalog / QC tests
python -m nbconvert --to notebook --execute --inplace notebooks/01_eda.ipynb   # re-run the EDA
python -m nbconvert --to notebook --execute --inplace --ExecutePreprocessor.timeout=1200 notebooks/02_tracker_decision_tree.ipynb   # tracker model (~6 min)
```

In VS Code, open the notebook and pick the `.venv` interpreter (or the "Python (agrivoltaics)" kernel).
Use `python -m nbconvert` rather than `jupyter nbconvert`, so the venv's own nbconvert runs even if
another Jupyter install is earlier on PATH.

## Data at a glance

The raw data is a Grafana export from 2026-09-24. Most series are **12-hour means** covering
mid-2025 to September 2026; precipitation is at 30 s resolution. Sensors sit in an open-field
reference plot (`R1`) and two crop beds under single-axis PV trackers (`S1`, `S2`). Details,
caveats and the QC rules are in [data/README.md](data/README.md).
