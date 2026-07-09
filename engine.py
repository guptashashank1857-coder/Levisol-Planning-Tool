"""
engine.py — Levisol planning engine.

Component 1: inventory norms (safety stock, reorder point, days of cover)
             per SKU x CFA and per SKU x Hub.
Component 2: least-cost production & distribution plan (MILP, CBC solver),
             always feasible — shortfalls appear as priced unmet demand,
             never as a solver crash.

Usage:
    python engine.py levisol_inputs.xlsx [output.xlsx]

Import from the Streamlit app:
    from engine import run_all
    result = run_all("levisol_inputs.xlsx")
"""
import sys
import time
import math
from statistics import NormalDist

import pandas as pd
import pulp

from check_inputs import load_inputs, validate, line_group, cfa_key, norm, SOURCE_TO_HUB

MONTHS = ["M1", "M2", "M3", "M4", "M5", "M6"]
LINE_GROUPS = ["<=1.5LT", "3-5LT", "7-20LT", "50LT", "180-210LT"]
HUBS = ["MHW", "MHE"]
CONTRACTUAL_MULT = 10          # objective weight so contractual SKUs are shorted last
FALLBACK_CV = 0.25             # monthly sigma fallback when history is unusable

def zval(p):
    return NormalDist().inv_cdf(min(max(float(p), 1e-6), 1 - 1e-9))


def make_solver(time_limit, gap, warm=False):
    """Prefer HiGHS (much faster on this batch-rounding MIP); fall back to CBC."""
    try:
        return pulp.HiGHS(msg=False, timeLimit=time_limit, gapRel=gap, warmStart=warm)
    except Exception:
        try:
            return pulp.PULP_CBC_CMD(msg=0, timeLimit=time_limit, gapRel=gap,
                                     threads=4, warmStart=warm)
        except Exception:
            return pulp.PULP_CBC_CMD(msg=0, timeLimit=time_limit, gapRel=gap, threads=4)


# ====================================================================
# COMPONENT 1 — INVENTORY NORMS
# ====================================================================
def compute_norms(bundle):
    d, st = bundle["data"], bundle["settings"]
    wd = float(st["working_days"])
    rss = norm(str(st.get("lt_var_method", "Additive"))) == "rss"

    sales = d["sales"].copy()
    fcst = d["fcst"].copy()
    lt = d["lt"].copy()
    for df in (sales, fcst, lt):
        df["ck"] = df["cfa"].map(cfa_key)

    # ---- tier assignment by cumulative 6-month volume share
    vol = sales.groupby("product")[MONTHS].sum().sum(axis=1).sort_values(ascending=False)
    cum = vol.cumsum() / max(vol.sum(), 1e-9)
    svc = d["service"].reset_index(drop=True)
    bounds = svc["vol_share"].cumsum().tolist()          # e.g. [.5, .8, .95, 1.0]
    tiers_seq = svc["tier"].astype(str).str.strip().tolist()
    z_tier = {t: zval(f) for t, f in zip(tiers_seq, svc["fill_rate"])}
    fill_tier = dict(zip(tiers_seq, svc["fill_rate"]))

    def tier_of(c):
        for t, b in zip(tiers_seq, bounds):
            if c <= b + 1e-9:
                return t
        return tiers_seq[-1]

    tier_map = {s: tier_of(c) for s, c in cum.items()}

    # ---- per SKU-CFA statistics
    m = sales.merge(fcst, on=["product", "ck"], suffixes=("_a", "_f"), how="left")
    a = m[[c + "_a" for c in MONTHS]].to_numpy(dtype=float)
    f = m[[c + "_f" for c in MONTHS]].to_numpy(dtype=float)
    err = pd.DataFrame(a - f)
    mean_month = pd.Series(a.mean(axis=1)).clip(lower=0)
    sig_month = err.std(axis=1, ddof=1)
    sig_month = sig_month.fillna(FALLBACK_CV * mean_month)

    nc = pd.DataFrame({
        "product": m["product"], "ck": m["ck"], "cfa": m["cfa_a"], "pack": m["pack_a"],
        "avg_daily_demand": mean_month / wd,
        "sigma_d_daily": sig_month / math.sqrt(wd),
    })
    nc["tier"] = nc["product"].map(tier_map).fillna(tiers_seq[-1])
    nc["fill_target"] = nc["tier"].map(fill_tier)
    nc["z"] = nc["tier"].map(z_tier)

    lt_cols = ["lt_prod", "lt_plant_hub", "lt_hub_cfa", "var_prod", "var_transit", "source"]
    nc = nc.merge(lt[["product", "ck"] + lt_cols], on=["product", "ck"], how="left")
    med = {c: lt[c].median() for c in lt_cols[:-1]}
    for c in lt_cols[:-1]:
        nc[c] = pd.to_numeric(nc[c], errors="coerce").fillna(med[c])
    nc["hub"] = nc["source"].map(lambda x: SOURCE_TO_HUB.get(norm(x), "MHW"))

    nc["lead_time_days"] = nc["lt_prod"] + nc["lt_plant_hub"] + nc["lt_hub_cfa"]
    if rss:
        nc["sigma_lt_days"] = (nc["var_prod"] ** 2 + nc["var_transit"] ** 2) ** 0.5
    else:
        nc["sigma_lt_days"] = nc["var_prod"] + nc["var_transit"]

    L, sd, dd, sl = (nc[c] for c in
                     ("lead_time_days", "sigma_d_daily", "avg_daily_demand", "sigma_lt_days"))
    nc["safety_stock_kl"] = nc["z"] * ((L * sd ** 2 + (dd * sl) ** 2) ** 0.5)
    nc["reorder_point_kl"] = dd * L + nc["safety_stock_kl"]
    nc["days_of_cover"] = (nc["reorder_point_kl"] / dd.replace(0, pd.NA)).fillna(0.0)

    # ---- hub norms: pooled demand of the CFAs each hub historically serves
    z_hub = zval(st["hub_service_level"])
    g = nc.assign(var_d=nc["sigma_d_daily"] ** 2,
                  lt_hub=nc["lt_prod"] + nc["lt_plant_hub"]) \
          .groupby(["product", "hub"])
    nh = g.agg(avg_daily_demand=("avg_daily_demand", "sum"),
               var_d=("var_d", "sum"),
               lead_time_days=("lt_hub", "max"),
               sigma_lt_days=("var_prod", "max"),
               n_cfas=("ck", "nunique")).reset_index()
    nh["sigma_d_daily"] = nh["var_d"] ** 0.5
    L, sd, dd, sl = (nh[c] for c in
                     ("lead_time_days", "sigma_d_daily", "avg_daily_demand", "sigma_lt_days"))
    nh["z"] = z_hub
    nh["safety_stock_kl"] = z_hub * ((L * sd ** 2 + (dd * sl) ** 2) ** 0.5)
    nh["reorder_point_kl"] = dd * L + nh["safety_stock_kl"]
    nh["days_of_cover"] = (nh["reorder_point_kl"] / dd.replace(0, pd.NA)).fillna(0.0)
    nh = nh.drop(columns=["var_d"])
    return nc, nh, tier_map


# ====================================================================
# REQUIREMENTS — operationalise the norms for January
# ====================================================================
def build_requirements(bundle, nc, nh):
    d = bundle["data"]
    jan = d["jan"].copy(); jan["ck"] = jan["cfa"].map(cfa_key)
    inv = d["inv"].copy(); inv["ck"] = inv["cfa"].map(cfa_key)
    hubmask = inv["cfa"].map(lambda x: "motherhub" in norm(x))
    oi_cfa = inv[~hubmask].groupby(["product", "ck"])["qty"].sum()
    inv_h = inv[hubmask].copy()
    inv_h["hub"] = inv_h["cfa"].map(lambda x: "MHW" if "west" in norm(x) else "MHE")
    oi_hub = inv_h.groupby(["product", "hub"])["qty"].sum()

    req = jan.groupby(["product", "ck"])["qty"].sum().rename("jan_fcst").reset_index()
    req["jan_fcst"] = req["jan_fcst"].fillna(0).clip(lower=0)
    req = req.merge(nc[["product", "ck", "safety_stock_kl", "tier"]],
                    on=["product", "ck"], how="left")
    req["safety_stock_kl"] = req["safety_stock_kl"].fillna(0)
    req["tier"] = req["tier"].fillna("D")
    req["opening_inv"] = [oi_cfa.get((p, c), 0.0) for p, c in zip(req["product"], req["ck"])]
    req["net_req"] = (req["jan_fcst"] + req["safety_stock_kl"] - req["opening_inv"]).clip(lower=0)

    hub = nh[["product", "hub", "safety_stock_kl"]].rename(
        columns={"safety_stock_kl": "hub_ss"}).copy()
    hub["hub_oi"] = [oi_hub.get((p, h), 0.0) for p, h in zip(hub["product"], hub["hub"])]
    return req, hub


# ====================================================================
# COMPONENT 2 — PRODUCTION & DISTRIBUTION MILP
# ====================================================================
def solve_plan(bundle, req, hub, nc, historical_only=False, time_limit=35, gap=0.01,
               start=None):
    d, st = bundle["data"], bundle["settings"]
    batch = float(st["batch_kl"])
    hub_pen = float(st["hub_ss_penalty"])

    plants = d["plants"]
    P = plants["plant"].astype(str).tolist()
    prodcost = dict(zip(plants["plant"], plants["prod_cost"].astype(float)))
    cap = {(p, g): float(plants.loc[plants["plant"] == p, f"cap_{g}"].iloc[0])
           for p in P for g in LINE_GROUPS}
    loc2code = {norm(r["location"]): str(r["plant"]) for _, r in plants.iterrows()}
    loc2code.update({norm(p): p for p in P})
    t1 = {(loc2code.get(norm(r["plant"]), str(r["plant"])), h): float(r[h])
          for _, r in d["t1"].iterrows() for h in HUBS}
    missing = [(p, h) for p in P for h in HUBS if (p, h) not in t1]
    if missing:
        raise ValueError(f"Plant->hub transport cost missing for lanes: {missing}")
    t2d = d["t2"].copy(); t2d["ck"] = t2d["cfa"].map(cfa_key)
    cfa_name = dict(zip(t2d["ck"], t2d["cfa"]))
    t2 = {(h, r["ck"]): float(r[h]) for _, r in t2d.iterrows() for h in HUBS}

    sku = d["sku"]
    pen = dict(zip(sku["product"], sku["penalty"].astype(float)))
    contractual = dict(zip(sku["product"], sku["contractual"]))
    line = dict(zip(sku["product"], sku["line_group"]))
    hist_hub = {(r["product"], r["ck"]): r["hub"] for _, r in nc.iterrows()}

    dem = {(r["product"], r["ck"]): float(r["net_req"])
           for _, r in req.iterrows() if r["net_req"] > 1e-9}
    ss_h = {(r["product"], r["hub"]): float(r["hub_ss"]) for _, r in hub.iterrows()}
    oi_h = {(r["product"], r["hub"]): float(r["hub_oi"]) for _, r in hub.iterrows()}

    S = sorted({s for s, _ in dem} |
               {s for (s, h), v in ss_h.items() if v > oi_h.get((s, h), 0.0) + 1e-9})

    prob = pulp.LpProblem("levisol_plan", pulp.LpMinimize)
    nb = {(s, p): pulp.LpVariable(f"n_{s}_{p}", lowBound=0,
                                  upBound=int(cap[(p, line[s])] // batch), cat="Integer")
          for s in S for p in P}
    f1 = {(s, p, h): pulp.LpVariable(f"f1_{s}_{p}_{h}", lowBound=0)
          for s in S for p in P for h in HUBS}
    allowed = (lambda s, c: [hist_hub.get((s, c), "MHW")]) if historical_only \
        else (lambda s, c: HUBS)
    f2 = {(s, h, c): pulp.LpVariable(f"f2_{s}_{h}_{c}", lowBound=0)
          for (s, c) in dem for h in allowed(s, c)}
    u = {(s, c): pulp.LpVariable(f"u_{s}_{c}", lowBound=0) for (s, c) in dem}
    hc = {(s, h): pulp.LpVariable(f"hc_{s}_{h}", lowBound=0) for s in S for h in HUBS}
    v = {(s, h): pulp.LpVariable(f"v_{s}_{h}", lowBound=0) for s in S for h in HUBS}

    prob += (
        pulp.lpSum(batch * nb[s, p] * prodcost[p] for s in S for p in P)
        + pulp.lpSum(f1[s, p, h] * t1[p, h] for s in S for p in P for h in HUBS)
        + pulp.lpSum(f2[k] * t2[(k[1], k[2])] for k in f2)
        + pulp.lpSum(u[k] * pen[k[0]] * (CONTRACTUAL_MULT if contractual.get(k[0]) else 1)
                     for k in u)
        + pulp.lpSum(v[k] * hub_pen for k in v)
    )

    for s in S:
        for p in P:                                   # everything produced ships out
            prob += pulp.lpSum(f1[s, p, h] for h in HUBS) == batch * nb[s, p]
        for h in HUBS:                                # hub balance + safety stock floor
            inflow = pulp.lpSum(f1[s, p, h] for p in P)
            outflow = pulp.lpSum(f2[s, h, c] for (s2, c) in dem
                                 if s2 == s and (s, h, c) in f2)
            prob += oi_h.get((s, h), 0.0) + inflow == outflow + hc[s, h]
            prob += hc[s, h] + v[s, h] >= ss_h.get((s, h), 0.0)
    for p in P:                                       # line capacity
        for g in LINE_GROUPS:
            prob += pulp.lpSum(batch * nb[s, p] for s in S if line[s] == g) <= cap[(p, g)]
    for (s, c) in dem:                                # serve or account for shortfall
        prob += pulp.lpSum(f2[s, h, c] for h in allowed(s, c)) + u[s, c] == dem[(s, c)]

    if start:                                         # warm start from a prior plan
        r = start["raw"]
        for k, var in nb.items():
            var.setInitialValue(int(round(r["n"].get(k, 0))))
        for grp, vs in (("f1", f1), ("f2", f2), ("u", u), ("hc", hc), ("v", v)):
            for k, var in vs.items():
                var.setInitialValue(r[grp].get(k, 0.0))

    t0 = time.time()
    prob.solve(make_solver(time_limit, gap, warm=start is not None))
    status = pulp.LpStatus[prob.status]
    elapsed = time.time() - t0
    proof = ("proven optimal (within gap)" if elapsed < time_limit - 1 and status == "Optimal"
             else "best plan found within time cap")
    gv = lambda x: max(0.0, x.value() or 0.0)

    costs = {
        "Production": sum(batch * gv(nb[s, p]) * prodcost[p] for s in S for p in P),
        "Transport plant->hub": sum(gv(f1[k]) * t1[(k[1], k[2])] for k in f1),
        "Transport hub->CFA": sum(gv(f2[k]) * t2[(k[1], k[2])] for k in f2),
        "Penalty (unmet demand)": sum(gv(u[k]) * pen[k[0]] for k in u),
        "Hub safety-stock shortfall": sum(gv(v[k]) * hub_pen for k in v),
    }
    sol = {
        "status": status, "solve_seconds": elapsed, "proof": proof, "costs": costs,
        "raw": {
            "n": {k: gv(x) for k, x in nb.items() if gv(x) > 1e-6},
            "f1": {k: gv(x) for k, x in f1.items() if gv(x) > 1e-6},
            "f2": {k: gv(x) for k, x in f2.items() if gv(x) > 1e-6},
            "u": {k: gv(x) for k, x in u.items() if gv(x) > 1e-6},
            "hc": {k: gv(x) for k, x in hc.items() if gv(x) > 1e-6},
            "v": {k: gv(x) for k, x in v.items() if gv(x) > 1e-6},
        },
        "objective": prob.objective.value(),
        "production": [(s, p, line[s], int(round(gv(nb[s, p]))), batch * gv(nb[s, p]))
                       for s in S for p in P if gv(nb[s, p]) > 0.5],
        "flows1": [(s, p, h, gv(f1[s, p, h])) for s in S for p in P for h in HUBS
                   if gv(f1[s, p, h]) > 1e-6],
        "flows2": [(k[0], k[1], cfa_name.get(k[2], k[2]), gv(f2[k]))
                   for k in f2 if gv(f2[k]) > 1e-6],
        "unmet": [(k[0], cfa_name.get(k[1], k[1]), dem[k], gv(u[k]),
                   gv(u[k]) * pen[k[0]], bool(contractual.get(k[0])))
                  for k in u if gv(u[k]) > 1e-6],
        "hub_stock": [(s, h, oi_h.get((s, h), 0.0),
                       sum(gv(f1[s, p, h]) for p in P),
                       sum(gv(f2[s, h, c]) for (s2, c) in dem
                           if s2 == s and (s, h, c) in f2),
                       gv(hc[s, h]), ss_h.get((s, h), 0.0), gv(v[s, h]))
                      for s in S for h in HUBS],
        "capacity": cap, "S": S, "line": line, "batch": batch, "dem": dem,
    }
    return sol


# ====================================================================
# OUTPUT WORKBOOK
# ====================================================================
def write_output(path, bundle, nc, nh, req, sol, bench_cost=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    HDR = PatternFill("solid", fgColor="007A33")
    HF = Font(name="Arial", bold=True, color="FFFFFF", size=10)
    TF = Font(name="Arial", bold=True, size=12, color="1F3B2C")
    wb = Workbook(); wb.remove(wb.active)

    def sheet(name, title, df, fmts=None):
        ws = wb.create_sheet(name)
        ws["A1"] = title; ws["A1"].font = TF
        ws.append([]); ws.append(list(df.columns))
        for c in ws[3]:
            c.fill = HDR; c.font = HF
            c.alignment = Alignment(horizontal="center", wrap_text=True)
        for r in df.itertuples(index=False):
            ws.append(list(r))
        for j, col in enumerate(df.columns, 1):
            ws.column_dimensions[get_column_letter(j)].width = min(
                max(len(str(col)) + 2, 12), 30)
            if fmts and col in fmts:
                for rr in range(4, 4 + len(df)):
                    ws.cell(row=rr, column=j).number_format = fmts[col]
        ws.freeze_panes = "A4"
        return ws

    # ---- Summary
    tot = sum(sol["costs"].values())
    total_req = sum(sol["dem"].values())
    total_unmet = sum(x[3] for x in sol["unmet"])
    hub_short_kl = sum(x[7] for x in sol["hub_stock"])
    rows = [("Solver status", sol["status"]),
            ("Solve mode", sol["proof"]),
            ("Solve time (s)", round(sol["solve_seconds"], 1)),
            ("Total plan cost (Rs)", round(tot)),
            *[(f"  - {k} (Rs)", round(cv)) for k, cv in sol["costs"].items()],
            ("Total net requirement (kl)", round(total_req, 1)),
            ("Requirement met (kl)", round(total_req - total_unmet, 1)),
            ("Requirement unmet (kl)", round(total_unmet, 1)),
            ("Hub safety-stock shortfall (kl)", round(hub_short_kl, 1)),
            ("Overall requirement fill", f"{(total_req - total_unmet) / total_req:.1%}"
             if total_req else "n/a"),
            ("Total production (kl)", round(sum(x[4] for x in sol["production"]), 1)),
            ("Batches produced", sum(x[3] for x in sol["production"]))]
    if bench_cost is not None:
        rows += [("Benchmark: historical-routing cost (Rs)", round(bench_cost)),
                 ("Savings vs benchmark (Rs)", round(bench_cost - tot)),
                 ("Savings vs benchmark (%)", f"{(bench_cost - tot) / bench_cost:.1%}")]
    summary = pd.DataFrame(rows, columns=["Metric", "Value"])
    ws = sheet("Summary", "PLAN SUMMARY — JANUARY 2026", summary)

    util = []
    prod_by = {}
    for s, p, g, b, kl in sol["production"]:
        prod_by[(p, g)] = prod_by.get((p, g), 0) + kl
    for p in sorted({k[0] for k in sol["capacity"]}):
        for g in LINE_GROUPS:
            c = sol["capacity"][(p, g)]
            q = prod_by.get((p, g), 0.0)
            util.append((p, g, c, round(q, 1), f"{q / c:.0%}" if c else "-"))
    start = len(summary) + 6
    ws.cell(row=start, column=1, value="LINE UTILISATION").font = TF
    for j, h in enumerate(["Plant", "Line", "Capacity (kl)", "Produced (kl)", "Util"], 1):
        cell = ws.cell(row=start + 1, column=j, value=h)
        cell.fill = HDR; cell.font = HF
    for i, r in enumerate(util):
        for j, val in enumerate(r, 1):
            ws.cell(row=start + 2 + i, column=j, value=val)

    # ---- detail sheets
    sheet("Production_Plan", "PRODUCTION PLAN BY SKU x PLANT (batches of 25 kl)",
          pd.DataFrame(sol["production"],
                       columns=["Product", "Plant", "Line group", "Batches", "kl"]),
          {"kl": "0"})
    sheet("Routing_PlantHub", "FLOWS PLANT -> HUB (kl)",
          pd.DataFrame(sol["flows1"], columns=["Product", "Plant", "Hub", "kl"]),
          {"kl": "0.0"})
    sheet("Routing_HubCFA", "DISPATCHES HUB -> CFA (kl)",
          pd.DataFrame(sol["flows2"], columns=["Product", "Hub", "CFA", "kl"]),
          {"kl": "0.00"})
    sheet("Hub_Stock", "HUB STOCK POSITION (kl)",
          pd.DataFrame(sol["hub_stock"],
                       columns=["Product", "Hub", "Opening", "Inflow", "Outflow",
                                "Closing", "SS target", "SS shortfall"]),
          {c: "0.00" for c in ["Opening", "Inflow", "Outflow", "Closing",
                               "SS target", "SS shortfall"]})
    un = pd.DataFrame(sol["unmet"],
                      columns=["Product", "CFA", "Net req (kl)", "Unmet (kl)",
                               "Penalty (Rs)", "Contractual"])
    if len(un):
        un = un.sort_values("Penalty (Rs)", ascending=False)
    sheet("Unmet_Demand", "UNMET REQUIREMENT — WHAT WE CHOSE NOT TO SUPPLY",
          un, {"Penalty (Rs)": "#,##0", "Unmet (kl)": "0.00", "Net req (kl)": "0.00"})

    nc_out = nc[["product", "cfa", "pack", "tier", "fill_target", "hub",
                 "avg_daily_demand", "sigma_d_daily", "lead_time_days", "sigma_lt_days",
                 "z", "safety_stock_kl", "reorder_point_kl", "days_of_cover"]].copy()
    nc_out.columns = ["Product", "CFA", "Pack size", "Tier", "Fill target", "Hub",
                      "Avg demand (kl/day)", "Sigma demand (kl/day)", "Lead time (days)",
                      "Sigma LT (days)", "z", "Safety stock (kl)", "Reorder point (kl)",
                      "Days of cover"]
    sheet("Norms_CFA", "INVENTORY NORMS PER SKU x CFA", nc_out,
          {c: "0.00" for c in nc_out.columns[6:]} | {"Fill target": "0%"})
    nh_out = nh[["product", "hub", "n_cfas", "avg_daily_demand", "sigma_d_daily",
                 "lead_time_days", "sigma_lt_days", "z", "safety_stock_kl",
                 "reorder_point_kl", "days_of_cover"]].copy()
    nh_out.columns = ["Product", "Hub", "# CFAs", "Avg demand (kl/day)",
                      "Sigma demand (kl/day)", "Lead time (days)", "Sigma LT (days)", "z",
                      "Safety stock (kl)", "Reorder point (kl)", "Days of cover"]
    sheet("Norms_Hub", "INVENTORY NORMS PER SKU x HUB", nh_out,
          {c: "0.00" for c in nh_out.columns[3:]})
    req_out = req.rename(columns={
        "product": "Product", "ck": "CFA key", "jan_fcst": "Jan forecast (kl)",
        "safety_stock_kl": "SS target (kl)", "opening_inv": "Opening inv (kl)",
        "net_req": "Net requirement (kl)", "tier": "Tier"})
    sheet("Requirements", "NET REQUIREMENT = max(0, forecast + SS - opening inventory)",
          req_out, {c: "0.00" for c in
                    ["Jan forecast (kl)", "SS target (kl)", "Opening inv (kl)",
                     "Net requirement (kl)"]})
    wb.save(path)


# ====================================================================
def run_all(input_path, output_path=None, benchmark=True, time_limit=35):
    bundle = load_inputs(input_path)
    issues, info = validate(bundle)
    if any(l == "FAIL" for l, _ in issues):
        return {"ok": False, "issues": issues, "info": info}
    nc, nh, tiers = compute_norms(bundle)
    req, hub = build_requirements(bundle, nc, nh)
    bench = None
    if benchmark:
        bench = solve_plan(bundle, req, hub, nc, historical_only=True,
                           time_limit=time_limit)
    sol = solve_plan(bundle, req, hub, nc, time_limit=time_limit, start=bench)
    if bench and sum(sol["costs"].values()) > sum(bench["costs"].values()) + 1:
        bench2 = dict(bench)
        bench2["proof"] = ("free-routing search found nothing better in the time cap; "
                           "historical-routing plan retained")
        sol = bench2
    if output_path:
        write_output(output_path, bundle, nc, nh, req, sol,
                     bench_cost=sum(bench["costs"].values()) if bench else None)
    return {"ok": True, "issues": issues, "info": info, "norms_cfa": nc, "norms_hub": nh,
            "requirements": req, "hub_req": hub, "solution": sol, "benchmark": bench}


def main():
    inp = sys.argv[1] if len(sys.argv) > 1 else "levisol_inputs.xlsx"
    out = sys.argv[2] if len(sys.argv) > 2 else "levisol_plan_output.xlsx"
    res = run_all(inp, out)
    if not res["ok"]:
        print("Input file failed validation:")
        for l, m in res["issues"]:
            print(f"  [{l}] {m}")
        return 1
    sol, bench = res["solution"], res["benchmark"]
    tot = sum(sol["costs"].values())
    print("=" * 64)
    print("LEVISOL PLAN — JANUARY 2026")
    print("=" * 64)
    print(f"Solver: {sol['status']} in {sol['solve_seconds']:.1f}s — {sol['proof']}   "
          f"(benchmark solve: {bench['solve_seconds']:.1f}s)")
    print(f"Total cost: Rs {tot:,.0f}")
    for k, v in sol["costs"].items():
        print(f"   {k:<28} Rs {v:>14,.0f}")
    if bench:
        b = sum(bench["costs"].values())
        print(f"Benchmark (historical routing): Rs {b:,.0f}  ->  "
              f"savings Rs {b - tot:,.0f} ({(b - tot) / b:.1%})")
    total_req = sum(sol["dem"].values())
    unmet = sum(x[3] for x in sol["unmet"])
    print(f"Requirement: {total_req:,.0f} kl | met {total_req - unmet:,.0f} kl "
          f"({(total_req - unmet) / total_req:.1%}) | unmet {unmet:,.1f} kl "
          f"across {len(sol['unmet'])} SKU-CFA rows")
    prod = sum(x[4] for x in sol["production"])
    print(f"Production: {prod:,.0f} kl in {sum(x[3] for x in sol['production'])} batches")
    by_plant = {}
    for s, p, g, b_, kl in sol["production"]:
        by_plant[p] = by_plant.get(p, 0) + kl
    for p, kl in sorted(by_plant.items()):
        print(f"   {p}: {kl:,.0f} kl")
    print("Output written:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
