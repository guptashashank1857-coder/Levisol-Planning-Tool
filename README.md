# Levisol Monthly Planning Tool

A working planning tool for the "Balancing Act" case: upload the monthly input
workbook, and the app validates it, computes inventory norms (safety stock,
reorder point, days of cover per SKU x CFA and per hub), and solves the
least-cost production & distribution plan — including what *not* to supply
when capacity runs out, and what that choice costs. It never crashes on
infeasibility: shortfalls come back as a priced, explained report.

## Repository layout

| File | Role |
|---|---|
| `app.py` | Streamlit front-end (this is the app entry point) |
| `engine.py` | Norms calculator + MILP optimizer (HiGHS, CBC fallback) |
| `check_inputs.py` | File loader + validation (reads the clean workbook **and** the original case-format file) |
| `sample_data/levisol_inputs.xlsx` | Bundled sample input |
| `requirements.txt` | Python dependencies |
| `.streamlit/config.toml` | Theme (Castrol green) and upload limit |

## Run locally

```bash
pip install -r requirements.txt
streamlit run app.py
```

Open http://localhost:8501, upload an input workbook (or click "load the
bundled sample data"), press **Run plan**.

## Host on Streamlit Community Cloud (free)

1. Push this folder to a GitHub repository (all files, including the
   `.streamlit/` and `sample_data/` folders).
2. Go to https://share.streamlit.io and sign in with GitHub.
3. **New app** → pick the repo and branch → set **Main file path** to `app.py`
   → **Deploy**.
4. First boot takes 2–3 minutes while dependencies install (`highspy` ships a
   prebuilt wheel, so the fast solver works on the cloud). You get a public
   URL like `https://<something>.streamlit.app` to share with judges.
5. Any `git push` to the repo redeploys automatically.

## Using the app

1. **Upload** the input workbook — the clean tool format or the organiser's
   original exhibit-style file; both are read automatically.
2. Review the **validation report** (errors block the run; warnings don't).
3. Press **Run plan** (~40 s at the default 35 s solver cap).
4. Read the tabs: Dashboard (cost waterfall, line utilisation, tier service),
   Production plan, Routing & map (India flow map + Sankey), Hub stock,
   Unmet demand ("what we chose not to supply"), Norms & requirements.
5. **Download the plan workbook** from the Dashboard tab, and save runs in the
   **Scenarios** tab to compare base vs what-if side by side.

## Assessment-day loop (practise this)

Receive the modified file → upload → read the validation screen aloud →
Run plan → narrate the Dashboard and Unmet demand tabs → save as a scenario
next to the base run to show the delta. Capacity cuts, demand shifts and
transport-cost changes all flow through with zero code edits.

## Troubleshooting

- **Solves feel slow** → `highspy` probably didn't install and the engine fell
  back to CBC; check `pip show highspy`, or raise the time-cap slider.
- **"Fix these before running"** → the validation report names the exact
  sheet/column problem; fix the workbook and re-upload.
- **Upload rejected** → files over 50 MB are blocked by config; the planning
  workbook is ~1 MB, so check you picked the right file.
- The best plan is usually found within ~20 s; the cap exists because proving
  optimality is structurally slow (batch rounding). The app labels each run
  honestly and never reports a plan worse than the historical-routing
  benchmark.
