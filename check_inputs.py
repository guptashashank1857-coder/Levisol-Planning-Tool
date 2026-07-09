"""
check_inputs.py — validate a Levisol planning input workbook.

Usage:
    python check_inputs.py levisol_inputs.xlsx

Reads BOTH layouts:
  * the clean tool workbook (levisol_inputs.xlsx), and
  * the original case-study data file (exhibit-style sheets),
because sheets are found by keyword and header rows are located by content,
not by fixed positions.

Also intended to be imported by the planning engine / Streamlit app:
    from check_inputs import load_inputs, validate, line_group
"""
import re
import sys
import pandas as pd

# ---------------------------------------------------------------- helpers
def norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())

def cfa_key(s):
    """'Kolkata CFA', 'Kolkata cfa' and 'Kolkata' all match."""
    return re.sub(r"cfa$", "", norm(s))

def find_col(df, *tokens, exclude=(), exact=None):
    for c in df.columns:
        n = norm(c)
        if exact and n == exact:
            return c
    for c in df.columns:
        n = norm(c)
        if any(t in n for t in tokens) and not any(x in n for x in exclude):
            return c
    return None

def header_row(raw, anchors):
    for i in range(min(8, len(raw))):
        row = {norm(v) for v in raw.iloc[i].tolist()}
        if any(a in row for a in anchors):
            return i
    return None

def frame(path, sheet, anchors):
    raw = pd.read_excel(path, sheet_name=sheet, header=None)
    h = header_row(raw, anchors)
    if h is None:
        return None
    df = raw.iloc[h + 1:].copy()
    df.columns = [" ".join(str(c).split()) for c in raw.iloc[h]]
    df = df.reset_index(drop=True)
    return df

def line_group(pack):
    """Map a pack size like '20 X 900 ML' to a production line group."""
    m = re.match(r"\s*([\d.]+)\s*[xX]\s*([\d.]+)\s*(ML|LT|KG|L)\s*$", str(pack).strip(), re.I)
    if not m:
        return None
    size, unit = float(m.group(2)), m.group(3).upper()
    litres = size / 1000 if unit == "ML" else size          # treat KG ~ litres (180 KG drum)
    if litres <= 1.5:
        return "<=1.5LT"
    if 3 <= litres <= 5:
        return "3-5LT"
    if 7 <= litres <= 20:
        return "7-20LT"
    if litres == 50:
        return "50LT"
    if 180 <= litres <= 210:
        return "180-210LT"
    return None

SOURCE_TO_HUB = {"east": "MHE", "restofindia": "MHW"}

# ---------------------------------------------------------------- loading
def detect_sheets(path):
    """Map dataset name -> sheet name, matching by keywords in either layout."""
    names = pd.ExcelFile(path).sheet_names
    out = {}
    for s in names:
        n = norm(s)
        if "readme" in n:
            continue
        if "setting" in n:
            out["settings"] = s
        elif "jan" in n:
            out["jan"] = s
        elif "opening" in n or "inventor" in n:
            out["inv"] = s
        elif "forecast" in n:
            out["fcst"] = s
        elif "sales" in n:
            out["sales"] = s
        elif "service" in n:
            out["service"] = s
        elif "lead" in n or "sourc" in n:
            out["lt"] = s
        elif ("hub" in n and "cfa" in n):
            out["t2"] = s
        elif "plant" in n and ("hub" in n or "transport" in n):
            out["t1"] = s
        elif "sku" in n or "portfolio" in n or "penalty" in n:
            out["sku"] = s
        elif "plant" in n or "production" in n:
            out["plants"] = s
    return out

def load_inputs(path):
    """Return {'data': dict of canonical DataFrames, 'settings': dict, 'issues': list}."""
    issues = []
    sheets = detect_sheets(path)
    need = ["plants", "t1", "t2", "sku", "lt", "service", "sales", "fcst", "inv", "jan"]
    for k in need:
        if k not in sheets:
            issues.append(("FAIL", f"Required dataset not found: '{k}' (no matching sheet name)"))
    data = {}

    def clean(df, keycol):
        df = df[df[keycol].notna()].copy()
        mask = df[keycol].astype(str).str.len() < 60      # drop footnote rows
        return df[mask].reset_index(drop=True)

    # ---- plants
    if "plants" in sheets:
        df = frame(path, sheets["plants"], {"plantcode"})
        if df is not None:
            c = {
                "plant": find_col(df, "plantcode"),
                "location": find_col(df, "location"),
                "cap_<=1.5LT": find_col(df, "15lt"),
                "cap_3-5LT": find_col(df, "35lt"),
                "cap_7-20LT": find_col(df, "720lt"),
                "cap_50LT": find_col(df, "50lt"),
                "cap_180-210LT": find_col(df, "180"),
                "prod_cost": find_col(df, "productioncost", "cost"),
            }
            if None in c.values():
                issues.append(("FAIL", f"Plants sheet: missing column(s) { [k for k,v in c.items() if v is None] }"))
            else:
                out = df[list(c.values())].copy(); out.columns = list(c.keys())
                data["plants"] = clean(out, "plant")
        else:
            issues.append(("FAIL", "Plants sheet found but header row not detected"))

    # ---- transport
    if "t1" in sheets:
        df = frame(path, sheets["t1"], {"fromplant"})
        if df is not None:
            c = {"plant": find_col(df, "fromplant"),
                 "MHW": find_col(df, "west"), "MHE": find_col(df, "east")}
            if None in c.values():
                issues.append(("FAIL", "Transport Plant->Hub: missing columns"))
            else:
                out = df[list(c.values())].copy(); out.columns = list(c.keys())
                data["t1"] = clean(out, "plant").dropna(subset=["MHW"]).reset_index(drop=True)
    if "t2" in sheets:
        df = frame(path, sheets["t2"], {"cfa"})
        if df is not None:
            c = {"cfa": find_col(df, exact="cfa"), "region": find_col(df, "region", exclude=("cfa",)),
                 "MHW": find_col(df, "west"), "MHE": find_col(df, "east")}
            if None in c.values():
                issues.append(("FAIL", "Transport Hub->CFA: missing columns"))
            else:
                out = df[list(c.values())].copy(); out.columns = list(c.keys())
                data["t2"] = clean(out, "cfa").dropna(subset=["MHW"]).reset_index(drop=True)

    # ---- sku portfolio
    if "sku" in sheets:
        df = frame(path, sheets["sku"], {"productname"})
        if df is not None:
            c = {"product": find_col(df, "productname"), "pack": find_col(df, "pack"),
                 "penalty": find_col(df, "penalty"), "contractual": find_col(df, "contract")}
            if None in c.values():
                issues.append(("FAIL", "SKU_Portfolio: missing columns"))
            else:
                out = df[list(c.values())].copy(); out.columns = list(c.keys())
                out = clean(out, "product")
                out["contractual"] = out["contractual"].astype(str).str.lower().str.contains("yes")
                out["penalty"] = pd.to_numeric(out["penalty"], errors="coerce")
                out["line_group"] = out["pack"].map(line_group)
                data["sku"] = out

    # ---- service levels
    if "service" in sheets:
        df = frame(path, sheets["service"], {"tier"})
        if df is not None:
            c = {"tier": find_col(df, exact="tier"), "vol_share": find_col(df, "volume"),
                 "fill_rate": find_col(df, "fill")}
            if None in c.values():
                issues.append(("FAIL", "ServiceLevels: missing columns"))
            else:
                out = df[list(c.values())].copy(); out.columns = list(c.keys())
                out = clean(out, "tier")
                for col in ("vol_share", "fill_rate"):
                    out[col] = (out[col].astype(str).str.replace("%", "", regex=False)
                                .astype(float))
                    out.loc[out[col] > 1, col] = out.loc[out[col] > 1, col] / 100
                data["service"] = out

    # ---- lead times
    if "lt" in sheets:
        df = frame(path, sheets["lt"], {"productname"})
        if df is not None:
            c = {"product": find_col(df, "productname"), "pack": find_col(df, "pack"),
                 "cfa": find_col(df, exact="cfa"), "source": find_col(df, "source"),
                 "lt_plant_hub": find_col(df, "planttohub"), "lt_hub_cfa": find_col(df, "hubtocfa"),
                 "lt_prod": find_col(df, "productionlead"), "var_prod": find_col(df, "productionvariab"),
                 "var_transit": find_col(df, "transit")}
            if None in c.values():
                issues.append(("FAIL", f"LeadTimes: missing column(s) { [k for k,v in c.items() if v is None] }"))
            else:
                out = df[list(c.values())].copy(); out.columns = list(c.keys())
                data["lt"] = clean(out, "product")

    # ---- monthly tables
    def monthly(key, qty_tokens=None):
        df = frame(path, sheets[key], {"productname"})
        if df is None:
            issues.append(("FAIL", f"{key}: header row not detected")); return None
        c = {"product": find_col(df, "productname"), "pack": find_col(df, "pack"),
             "cfa": find_col(df, "cfahub", exact="cfa") or find_col(df, "cfa", exclude=("region",))}
        if None in c.values():
            issues.append(("FAIL", f"{key}: missing id columns")); return None
        out = df.rename(columns={v: k for k, v in c.items()})
        if qty_tokens:
            q = find_col(df, *qty_tokens)
            if q is None:
                issues.append(("FAIL", f"{key}: quantity column not found")); return None
            out = out[["product", "pack", "cfa", q]].rename(columns={q: "qty"})
            out["qty"] = pd.to_numeric(out["qty"], errors="coerce")
        else:
            mcols = [col for col in df.columns
                     if any(m in norm(col) for m in ("jul", "aug", "sep", "oct", "nov", "dec"))]
            if len(mcols) != 6:
                issues.append(("FAIL", f"{key}: expected 6 month columns, found {len(mcols)}")); return None
            out = out[["product", "pack", "cfa"] + mcols]
            out.columns = ["product", "pack", "cfa", "M1", "M2", "M3", "M4", "M5", "M6"]
            for m in ("M1", "M2", "M3", "M4", "M5", "M6"):
                out[m] = pd.to_numeric(out[m], errors="coerce")
        return clean(out, "product")

    if "sales" in sheets: data["sales"] = monthly("sales")
    if "fcst" in sheets:  data["fcst"] = monthly("fcst")
    if "inv" in sheets:   data["inv"] = monthly("inv", qty_tokens=("jan", "26", "kl"))
    if "jan" in sheets:   data["jan"] = monthly("jan", qty_tokens=("jan", "26", "kl"))

    # ---- settings (defaults if sheet absent — original case file has none)
    settings = {"working_days": 30, "batch_kl": 25, "hub_service_level": 0.98,
                "hub_ss_penalty": 50000, "lt_var_method": "Additive"}
    if "settings" in sheets:
        df = frame(path, sheets["settings"], {"parameter"})
        if df is not None:
            pcol, vcol = find_col(df, "parameter"), find_col(df, exact="value")
            for _, r in df.iterrows():
                p = norm(r[pcol])
                if "workingday" in p:   settings["working_days"] = float(r[vcol])
                elif "batch" in p:      settings["batch_kl"] = float(r[vcol])
                elif "servicelevel" in p: settings["hub_service_level"] = float(r[vcol])
                elif "shortfall" in p or "sspenalty" in p: settings["hub_ss_penalty"] = float(r[vcol])
                elif "variab" in p or "method" in p: settings["lt_var_method"] = str(r[vcol]).strip()
    else:
        issues.append(("WARN", "No Settings sheet — using defaults (30 days, 25 kl batch, 98% hub SL)"))

    return {"data": data, "settings": settings, "issues": issues}

# ------------------------------------------------------------- validation
def validate(bundle):
    d, s = bundle["data"], bundle["settings"]
    issues = list(bundle["issues"])
    add = lambda lvl, msg: issues.append((lvl, msg))
    info = []

    if any(l == "FAIL" for l, _ in issues):
        return issues, info

    sku, jan, lt, sales, fcst, inv = (d[k] for k in ("sku", "jan", "lt", "sales", "fcst", "inv"))
    plants, t2, svc = d["plants"], d["t2"], d["service"]

    key = lambda df: df["product"].astype(str) + "|" + df["cfa"].map(cfa_key)

    # structure
    for name, df in (("Sales_History", sales), ("Forecast_History", fcst),
                     ("Jan_Forecast", jan), ("LeadTimes", lt)):
        dup = key(df).duplicated().sum()
        if dup:
            add("FAIL", f"{name}: {dup} duplicate SKU-CFA rows")
    if key(inv).duplicated().sum():
        add("FAIL", "Opening_Inventory: duplicate SKU-location rows")

    # cross references
    bad_sku = set(jan["product"]) - set(sku["product"])
    if bad_sku:
        add("FAIL", f"Jan_Forecast contains {len(bad_sku)} SKU(s) not in SKU_Portfolio: {sorted(bad_sku)[:5]}")
    t2_keys = set(t2["cfa"].map(cfa_key))
    bad_cfa = {x for x in jan["cfa"].astype(str) if cfa_key(x) not in t2_keys}
    if bad_cfa:
        add("FAIL", f"Jan_Forecast contains CFA(s) missing from Transport_HubCFA: {sorted(bad_cfa)}")
    is_hub = inv["cfa"].map(lambda x: "motherhub" in norm(x))
    unk_loc = {x for x in inv.loc[~is_hub, "cfa"].astype(str) if cfa_key(x) not in t2_keys}
    if unk_loc:
        add("WARN", f"Opening_Inventory has unrecognised location(s): {sorted(unk_loc)[:5]}")

    unmapped = sku[sku["line_group"].isna()]
    if len(unmapped):
        add("FAIL", f"{len(unmapped)} pack size(s) don't map to any capacity line: {unmapped['pack'].unique().tolist()}")

    bad_src = {x for x in lt["source"].astype(str) if norm(x) not in SOURCE_TO_HUB}
    if bad_src:
        add("FAIL", f"LeadTimes 'Source' has unexpected value(s): {sorted(bad_src)}")

    jk, lk, sk = set(key(jan)), set(key(lt)), set(key(sales))
    if jk - lk:
        add("WARN", f"{len(jk - lk)} Jan demand rows have no LeadTimes row (norms will need a fallback)")
    if jk - sk:
        add("WARN", f"{len(jk - sk)} Jan demand rows have no sales history (new SKU-CFA combos)")
    cfa_inv = inv[~is_hub]
    if jk - set(key(cfa_inv)):
        add("WARN", f"{len(jk - set(key(cfa_inv)))} Jan demand rows have no opening inventory (treated as 0)")

    # values: negatives in history = likely returns (warn); elsewhere they are errors (fail)
    mm = ["M1", "M2", "M3", "M4", "M5", "M6"]
    ret = int((sales[mm] < 0).sum().sum()) + int((fcst[mm] < 0).sum().sum())
    if ret:
        add("WARN", f"{ret} negative value(s) in sales/forecast history — treated as returns, kept in averages")
    hard = sum(int((df[c] < 0).sum().sum()) for df, c in
               ((jan, ["qty"]), (inv, ["qty"]), (sku, ["penalty"])))
    if hard:
        add("FAIL", f"{hard} negative value(s) in demand / inventory / penalty data")
    z = int((jan["qty"].fillna(0) <= 0).sum())
    if z:
        add("WARN", f"{z} Jan_Forecast rows have zero/blank demand (skipped in planning)")
    zs = int((sales[["M1","M2","M3","M4","M5","M6"]].fillna(0) <= 0).any(axis=1).sum())
    if zs:
        add("WARN", f"{zs} sales rows contain a zero month (fine, but check if expected)")

    # settings & service levels
    if not 0.5 <= s["hub_service_level"] <= 1:
        add("FAIL", f"Hub service level {s['hub_service_level']} outside (0.5, 1]")
    if abs(svc["vol_share"].sum() - 1) > 0.01:
        add("WARN", f"Tier volume shares sum to {svc['vol_share'].sum():.2f}, expected 1.00")
    if not svc["fill_rate"].between(0.5, 1).all():
        add("FAIL", "One or more tier fill rates outside (0.5, 1]")
    if norm(s["lt_var_method"]) not in ("additive", "rss"):
        add("WARN", f"Lead-time variability method '{s['lt_var_method']}' not recognised; will use Additive")

    # info summary
    info.append(f"SKUs: {sku['product'].nunique()}   CFAs: {t2['cfa'].nunique()}   "
                f"Demand rows: {len(jan)}   Contractual SKUs: {int(sku['contractual'].sum())}")
    info.append(f"Opening inventory: {inv['qty'].sum():,.0f} kl "
                f"(CFA {cfa_inv['qty'].sum():,.0f} / hubs {inv['qty'].sum() - cfa_inv['qty'].sum():,.0f})")
    info.append(f"Settings: {s['working_days']:.0f} working days, {s['batch_kl']:.0f} kl batch, "
                f"hub SL {s['hub_service_level']:.0%}, LT variability: {s['lt_var_method']}")

    jl = jan.assign(line=jan["pack"].map(line_group)).groupby("line")["qty"].sum()
    caps = {g: plants[f"cap_{g}"].sum() for g in ("<=1.5LT", "3-5LT", "7-20LT", "50LT", "180-210LT")}
    info.append("Capacity vs Jan-26 gross demand by line (kl):")
    for g in ("<=1.5LT", "3-5LT", "7-20LT", "50LT", "180-210LT"):
        dem = jl.get(g, 0.0); cap = caps[g]
        flag = "  << TIGHT" if cap and dem / cap > 0.85 else ""
        info.append(f"   {g:<10} demand {dem:7,.0f}  capacity {cap:7,.0f}  util {dem/cap if cap else 0:5.0%}{flag}")
    return issues, info

# ------------------------------------------------------------------ main
def main(path):
    print("=" * 62)
    print("LEVISOL INPUT FILE HEALTH CHECK")
    print(f"File: {path}")
    print("=" * 62)
    bundle = load_inputs(path)
    issues, info = validate(bundle)
    fails = [m for l, m in issues if l == "FAIL"]
    warns = [m for l, m in issues if l == "WARN"]
    got = len(bundle["data"])
    print(f"Datasets loaded: {got}/10")
    for m in fails: print(f"  [FAIL] {m}")
    for m in warns: print(f"  [WARN] {m}")
    if not fails and not warns:
        print("  [OK]   No issues found")
    print("-" * 62)
    for m in info: print("  " + m)
    print("-" * 62)
    if fails:
        print(f"RESULT: FAIL — fix {len(fails)} issue(s) before running the plan"); return 1
    print(f"RESULT: PASS ({len(warns)} warning(s)) — file is ready for the planning engine")
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "levisol_inputs.xlsx"))
