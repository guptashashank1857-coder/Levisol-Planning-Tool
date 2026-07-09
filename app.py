"""
app.py — Levisol Monthly Planning Tool (Streamlit front-end).

Upload the input workbook, validate it, run the plan, read the results.
All mathematics lives in engine.py / check_inputs.py; this file is the screen.

Run locally:      streamlit run app.py
Import-test mode: LEVISOL_APP_TEST=1 python -c "import app"
"""
import hashlib
import os
import tempfile
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from check_inputs import load_inputs, validate, cfa_key
from engine import run_all, LINE_GROUPS

# ---------------------------------------------------------------- identity
GREEN, GOLD, DARK, SAGE, RED = "#007A33", "#C9A227", "#1F3B2C", "#5B7F6B", "#C0392B"
HUB_COLOR = {"MHW": GREEN, "MHE": GOLD}
SAMPLE = Path(__file__).parent / "sample_data" / "levisol_inputs.xlsx"

CITY = {  # lat, lon — for the flow map
    "guwahati": (26.144, 91.736), "kolkata": (22.573, 88.364),
    "jamshedpur": (22.805, 86.203), "kanpur": (26.450, 80.332),
    "haryana": (29.059, 76.086), "rajpura": (30.484, 76.594),
    "bhiwandi": (19.297, 73.063), "ahmedabad": (23.023, 72.571),
    "bangalore": (12.972, 77.594), "hyderabad": (17.385, 78.487),
}
PLANT_XY = {"BOM": (19.076, 72.878), "AHM": (23.023, 72.571), "KOL": (22.573, 88.364)}
HUB_XY = {"MHW": (19.60, 73.60), "MHE": (23.10, 87.90)}   # assumed hub locations


def money(x):
    if abs(x) >= 1e7:
        return f"₹ {x / 1e7:,.2f} cr"
    if abs(x) >= 1e5:
        return f"₹ {x / 1e5:,.1f} lakh"
    return f"₹ {x:,.0f}"


# ---------------------------------------------------------------- pure helpers
def frames(res):
    """Solution lists -> DataFrames for display."""
    sol = res["solution"]
    return {
        "prod": pd.DataFrame(sol["production"],
                             columns=["Product", "Plant", "Line group", "Batches", "kl"]),
        "f1": pd.DataFrame(sol["flows1"], columns=["Product", "Plant", "Hub", "kl"]),
        "f2": pd.DataFrame(sol["flows2"], columns=["Product", "Hub", "CFA", "kl"]),
        "unmet": pd.DataFrame(sol["unmet"],
                              columns=["Product", "CFA", "Net req (kl)", "Unmet (kl)",
                                       "Penalty (Rs)", "Contractual"]),
        "hub": pd.DataFrame(sol["hub_stock"],
                            columns=["Product", "Hub", "Opening", "Inflow", "Outflow",
                                     "Closing", "SS target", "SS shortfall"]),
    }


def kpis(res):
    sol, bench = res["solution"], res["benchmark"]
    total = sum(sol["costs"].values())
    req = sum(sol["dem"].values())
    unmet = sum(x[3] for x in sol["unmet"])
    hub_short = sum(x[7] for x in sol["hub_stock"])
    out = {
        "total": total, "req": req, "unmet": unmet,
        "fill": (req - unmet) / req if req else 1.0,
        "hub_short": hub_short,
        "contractual_shorted": sum(1 for x in sol["unmet"] if x[5]),
        "produced": sum(x[4] for x in sol["production"]),
        "batches": sum(x[3] for x in sol["production"]),
        "bench": sum(bench["costs"].values()) if bench else None,
    }
    out["savings"] = (out["bench"] - total) if out["bench"] is not None else None
    return out


def tier_fill(res):
    """Requirement fill achieved per tier vs target."""
    req = res["requirements"]
    tiers = res["norms_cfa"][["product", "tier", "fill_target"]].drop_duplicates("product")
    tmap = dict(zip(tiers["product"], tiers["tier"]))
    fmap = dict(zip(tiers["tier"], tiers["fill_target"]))
    by = req.assign(tier=req["product"].map(tmap)).groupby("tier")["net_req"].sum()
    un = {}
    for s, _c, _r, u, _p, _k in res["solution"]["unmet"]:
        t = tmap.get(s, "D")
        un[t] = un.get(t, 0.0) + u
    rows = [(t, fmap.get(t), by.get(t, 0.0), un.get(t, 0.0),
             (by.get(t, 0.0) - un.get(t, 0.0)) / by.get(t, 1e-9))
            for t in sorted(by.index)]
    return pd.DataFrame(rows, columns=["Tier", "Target fill", "Net req (kl)",
                                       "Unmet (kl)", "Achieved fill"])


def fig_waterfall(costs):
    keys = list(costs)
    fig = go.Figure(go.Waterfall(
        orientation="v",
        measure=["relative"] * len(keys) + ["total"],
        x=[k.replace(" (unmet demand)", "") for k in keys] + ["Total"],
        y=[costs[k] for k in keys] + [0],
        text=[money(costs[k]) for k in keys] + [money(sum(costs.values()))],
        textposition="outside",
        connector={"line": {"color": SAGE, "width": 1}},
        increasing={"marker": {"color": GREEN}},
        totals={"marker": {"color": DARK}},
    ))
    fig.update_layout(title="Where the money goes", showlegend=False, height=380,
                      margin=dict(l=10, r=10, t=48, b=10),
                      yaxis_title="₹", plot_bgcolor="white")
    return fig


def fig_util(sol):
    rows = []
    prod = {}
    for _s, p, g, _b, kl in sol["production"]:
        prod[(p, g)] = prod.get((p, g), 0) + kl
    for (p, g), cap in sorted(sol["capacity"].items()):
        if cap > 0:
            rows.append((f"{p} · {g}", cap, prod.get((p, g), 0.0)))
    df = pd.DataFrame(rows, columns=["line", "cap", "made"])
    fig = go.Figure()
    fig.add_bar(y=df["line"], x=df["cap"], orientation="h", name="Capacity",
                marker_color="#D9E4DD")
    fig.add_bar(y=df["line"], x=df["made"], orientation="h", name="Planned",
                marker_color=GREEN,
                text=[f"{m / c:.0%}" for m, c in zip(df["made"], df["cap"])],
                textposition="outside")
    fig.update_layout(barmode="overlay", title="Line utilisation (kl / month)",
                      height=420, margin=dict(l=10, r=30, t=48, b=10),
                      legend=dict(orientation="h", y=1.08), plot_bgcolor="white")
    return fig


def fig_sankey(f1, f2):
    p2h = f1.groupby(["Plant", "Hub"])["kl"].sum().reset_index()
    h2c = f2.groupby(["Hub", "CFA"])["kl"].sum().reset_index()
    plants = sorted(p2h["Plant"].unique())
    hubs = ["MHW", "MHE"]
    cfas = h2c.groupby("CFA")["kl"].sum().sort_values(ascending=False).index.tolist()
    nodes = plants + hubs + cfas
    idx = {n: i for i, n in enumerate(nodes)}
    colors = [DARK] * len(plants) + [HUB_COLOR[h] for h in hubs] + [SAGE] * len(cfas)
    links = dict(source=[], target=[], value=[], color=[])
    for _, r in p2h.iterrows():
        links["source"].append(idx[r["Plant"]]); links["target"].append(idx[r["Hub"]])
        links["value"].append(r["kl"]); links["color"].append("rgba(31,59,44,.35)")
    for _, r in h2c.iterrows():
        links["source"].append(idx[r["Hub"]]); links["target"].append(idx[r["CFA"]])
        links["value"].append(r["kl"])
        links["color"].append("rgba(0,122,51,.45)" if r["Hub"] == "MHW"
                              else "rgba(201,162,39,.55)")
    fig = go.Figure(go.Sankey(
        node=dict(label=nodes, color=colors, pad=14, thickness=14),
        link=links))
    fig.update_layout(title="Volume flow: plants → hubs → CFAs (kl)", height=460,
                      margin=dict(l=10, r=10, t=48, b=10))
    return fig


def fig_map(f1, f2):
    fig = go.Figure()
    p2h = f1.groupby(["Plant", "Hub"])["kl"].sum().reset_index()
    h2c = f2.groupby(["Hub", "CFA"])["kl"].sum().reset_index()
    top = max(h2c["kl"].max(), 1.0)
    for _, r in p2h.iterrows():
        a, b = PLANT_XY.get(r["Plant"]), HUB_XY.get(r["Hub"])
        if a and b and r["kl"] > 0.5:
            fig.add_trace(go.Scattergeo(
                lat=[a[0], b[0]], lon=[a[1], b[1]], mode="lines",
                line=dict(width=1 + 5 * r["kl"] / top, color="rgba(31,59,44,.45)",
                          dash="dot"),
                hoverinfo="text", text=f"{r['Plant']} → {r['Hub']}: {r['kl']:,.0f} kl",
                showlegend=False))
    for _, r in h2c.iterrows():
        b, c = HUB_XY.get(r["Hub"]), CITY.get(cfa_key(r["CFA"]))
        if b and c and r["kl"] > 0.5:
            col = "rgba(0,122,51,.6)" if r["Hub"] == "MHW" else "rgba(201,162,39,.75)"
            fig.add_trace(go.Scattergeo(
                lat=[b[0], c[0]], lon=[b[1], c[1]], mode="lines",
                line=dict(width=1 + 6 * r["kl"] / top, color=col),
                hoverinfo="text", text=f"{r['Hub']} → {r['CFA']}: {r['kl']:,.0f} kl",
                showlegend=False))
    fig.add_trace(go.Scattergeo(
        lat=[v[0] for v in PLANT_XY.values()], lon=[v[1] for v in PLANT_XY.values()],
        text=list(PLANT_XY), mode="markers+text", textposition="bottom center",
        marker=dict(size=13, symbol="square", color=DARK), name="Plants"))
    fig.add_trace(go.Scattergeo(
        lat=[v[0] for v in HUB_XY.values()], lon=[v[1] for v in HUB_XY.values()],
        text=list(HUB_XY), mode="markers+text", textposition="top center",
        marker=dict(size=15, symbol="diamond",
                    color=[HUB_COLOR[h] for h in HUB_XY]), name="Hubs"))
    dem = h2c.groupby("CFA")["kl"].sum()
    lats, lons, labels, sizes = [], [], [], []
    for cfa, kl in dem.items():
        c = CITY.get(cfa_key(cfa))
        if c:
            lats.append(c[0]); lons.append(c[1])
            labels.append(f"{cfa} ({kl:,.0f} kl)")
            sizes.append(7 + 14 * kl / max(dem.max(), 1))
    fig.add_trace(go.Scattergeo(
        lat=lats, lon=lons, text=labels, mode="markers+text",
        textposition="middle right", textfont=dict(size=10),
        marker=dict(size=sizes, color=SAGE, line=dict(width=1, color="white")),
        name="CFAs"))
    fig.update_geos(scope="asia", fitbounds="locations", resolution=50,
                    showcountries=True, countrycolor="#CBD5CF",
                    landcolor="#F5F8F6", showland=True)
    fig.update_layout(title="Dispatch map — line width ∝ volume "
                            "(hub locations assumed near Bhiwandi / Kolkata)",
                      height=560, margin=dict(l=0, r=0, t=48, b=0),
                      legend=dict(orientation="h", y=0.02, x=0.02))
    return fig


def shortfall_story(k, unmet_df):
    if k["unmet"] < 0.05:
        return "All CFA requirements met in full."
    bits = [f"{k['unmet']:,.1f} kl unmet across {len(unmet_df)} SKU–CFA rows "
            f"(penalty {money(unmet_df['Penalty (Rs)'].sum())})."]
    bits.append("No contractual SKU was shorted." if k["contractual_shorted"] == 0
                else f"⚠ {k['contractual_shorted']} contractual rows shorted — "
                     "capacity could not cover them even at 10× weighting.")
    return " ".join(bits)


# ---------------------------------------------------------------- app plumbing
def stage_input(data: bytes, name: str):
    ss = st.session_state
    h = hashlib.md5(data).hexdigest()[:12]
    if ss.get("input_hash") == h:
        return
    path = os.path.join(tempfile.gettempdir(), f"levisol_{h}.xlsx")
    with open(path, "wb") as f:
        f.write(data)
    bundle = load_inputs(path)
    issues, info = validate(bundle)
    ss.update(input_hash=h, input_path=path, input_name=name,
              val_issues=issues, val_info=info)
    ss.pop("result", None); ss.pop("out_bytes", None)


def render_validation():
    ss = st.session_state
    fails = [m for l, m in ss["val_issues"] if l == "FAIL"]
    warns = [m for l, m in ss["val_issues"] if l == "WARN"]
    if fails:
        st.error("**Fix these before running** — the file structure is not usable yet:\n\n"
                 + "\n".join(f"- {m}" for m in fails))
    elif warns:
        with st.expander(f"File loaded — {len(warns)} warning(s), safe to run", True):
            for m in warns:
                st.markdown(f"- ⚠ {m}")
    else:
        st.success("File loaded — no issues found.")
    with st.expander("What the file contains"):
        for m in ss["val_info"]:
            st.text(m)
    return not fails


def render_results():
    ss = st.session_state
    res = ss["result"]
    sol = res["solution"]
    f = frames(res)
    k = kpis(res)

    c = st.columns(5)
    c[0].metric("Total plan cost", money(k["total"]))
    c[1].metric("Savings vs historical routing",
                money(k["savings"]) if k["savings"] is not None else "—",
                f"{k['savings'] / k['bench']:.1%}" if k["bench"] else None)
    c[2].metric("Requirement fill", f"{k['fill']:.1%}",
                f"-{k['unmet']:,.1f} kl unmet" if k["unmet"] > 0.05 else "all met",
                delta_color="inverse" if k["unmet"] > 0.05 else "off")
    c[3].metric("Hub safety-stock gap", f"{k['hub_short']:,.0f} kl")
    c[4].metric("Production", f"{k['produced']:,.0f} kl", f"{k['batches']} batches",
                delta_color="off")
    if k["contractual_shorted"]:
        st.error(f"⚠ {k['contractual_shorted']} contractual SKU rows could not be "
                 "fully supplied — see the Unmet demand tab.")
    st.caption(f"Solve: {sol['proof']} · {sol['solve_seconds']:.0f}s · "
               f"input: {ss.get('input_name', '')}")

    tabs = st.tabs(["Dashboard", "Production plan", "Routing & map", "Hub stock",
                    "Unmet demand", "Norms & requirements", "Scenarios"])

    with tabs[0]:
        a, b = st.columns(2)
        a.plotly_chart(fig_waterfall(sol["costs"]), width="stretch")
        b.plotly_chart(fig_util(sol), width="stretch")
        st.markdown("**Service by tier**")
        tf = tier_fill(res)
        st.dataframe(tf, hide_index=True, width="stretch",
                     column_config={
                         "Target fill": st.column_config.NumberColumn(format="%.0f%%"),
                         "Achieved fill": st.column_config.ProgressColumn(
                             format="%.1f%%", min_value=0, max_value=1)})
        st.info(shortfall_story(k, f["unmet"]))
        st.download_button("⬇ Download the full plan workbook (.xlsx)",
                           ss["out_bytes"],
                           file_name=f"levisol_plan_{ss['input_hash']}.xlsx",
                           width="stretch")

    with tabs[1]:
        st.markdown("Batches of 25 kl per SKU per plant. Pivot below; full detail after.")
        piv = f["prod"].pivot_table(index="Product", columns="Plant", values="kl",
                                    aggfunc="sum", fill_value=0)
        st.dataframe(piv, width="stretch", height=320)
        st.dataframe(f["prod"], hide_index=True, width="stretch")

    with tabs[2]:
        st.plotly_chart(fig_map(f["f1"], f["f2"]), width="stretch")
        st.plotly_chart(fig_sankey(f["f1"], f["f2"]), width="stretch")
        a, b = st.columns(2)
        a.markdown("**Plant → hub (kl)**")
        a.dataframe(f["f1"].groupby(["Plant", "Hub"])["kl"].sum().reset_index(),
                    hide_index=True, width="stretch")
        b.markdown("**Hub → CFA (kl)**")
        b.dataframe(f["f2"].groupby(["Hub", "CFA"])["kl"].sum().reset_index()
                    .sort_values("kl", ascending=False),
                    hide_index=True, width="stretch")

    with tabs[3]:
        st.markdown("Closing stock vs the safety-stock target at each hub. "
                    "Gaps smaller than one 25 kl batch's economics are left open "
                    "on purpose — plugging them would cost more than the penalty.")
        st.dataframe(f["hub"].sort_values("SS shortfall", ascending=False),
                     hide_index=True, width="stretch", height=420)

    with tabs[4]:
        if len(f["unmet"]) == 0:
            st.success("Nothing was shorted — every CFA requirement is covered.")
        else:
            st.markdown("**What we chose not to supply, and what it costs.** "
                        "Rows are priced at the SKU's commercial penalty; contractual "
                        "SKUs carry a 10× weight in the objective so they are "
                        "sacrificed last.")
            show = f["unmet"].sort_values("Penalty (Rs)", ascending=False)
            st.dataframe(show, hide_index=True, width="stretch",
                         column_config={"Penalty (Rs)":
                                        st.column_config.NumberColumn(format="%.0f")})

    with tabs[5]:
        nc, nh = res["norms_cfa"], res["norms_hub"]
        a, b = st.columns([1, 2])
        sku_pick = a.selectbox("SKU", ["All"] + sorted(nc["product"].unique()))
        cfa_pick = b.selectbox("CFA", ["All"] + sorted(nc["cfa"].astype(str).unique()))
        view = nc.copy()
        if sku_pick != "All":
            view = view[view["product"] == sku_pick]
        if cfa_pick != "All":
            view = view[view["cfa"] == cfa_pick]
        cols = {"product": "Product", "cfa": "CFA", "tier": "Tier",
                "hub": "Hub", "avg_daily_demand": "Avg demand (kl/d)",
                "sigma_d_daily": "σ demand (kl/d)", "lead_time_days": "LT (d)",
                "sigma_lt_days": "σ LT (d)", "safety_stock_kl": "Safety stock (kl)",
                "reorder_point_kl": "Reorder point (kl)", "days_of_cover": "Days of cover"}
        st.markdown(f"**CFA norms** — {len(view)} rows")
        st.dataframe(view[list(cols)].rename(columns=cols).round(3),
                     hide_index=True, width="stretch", height=340)
        st.caption("Days of cover is not meaningful for near-zero movers "
                   "(σ ≫ demand): the stock in kl is right, the ratio explodes.")
        st.markdown("**Hub norms** (98% service level, pooled CFA demand)")
        hv = nh if sku_pick == "All" else nh[nh["product"] == sku_pick]
        st.dataframe(hv.round(3), hide_index=True, width="stretch", height=260)
        st.markdown("**Net requirement bridge** — forecast + safety stock − opening stock")
        rq = res["requirements"]
        rv = rq if sku_pick == "All" else rq[rq["product"] == sku_pick]
        st.dataframe(rv.round(2), hide_index=True, width="stretch", height=260)

    with tabs[6]:
        ss.setdefault("scenarios", [])
        a, b = st.columns([3, 1])
        name = a.text_input("Scenario name", value=f"Run {len(ss['scenarios']) + 1}")
        if b.button("Save this run", width="stretch"):
            ss["scenarios"].append({
                "Scenario": name, "Input": ss.get("input_name", ""),
                "Total cost (₹)": round(k["total"]),
                "Savings vs benchmark (₹)": round(k["savings"]) if k["savings"] else 0,
                "Fill %": round(k["fill"] * 100, 1),
                "Unmet (kl)": round(k["unmet"], 1),
                "Hub SS gap (kl)": round(k["hub_short"], 1),
            })
        if ss["scenarios"]:
            sc = pd.DataFrame(ss["scenarios"])
            base = sc.iloc[0]["Total cost (₹)"]
            sc["Δ vs first (₹)"] = sc["Total cost (₹)"] - base
            st.dataframe(sc, hide_index=True, width="stretch")
            if st.button("Clear scenarios"):
                ss["scenarios"] = []
                st.rerun()
        else:
            st.caption("Run a plan, name it, and save it here — then change the "
                       "input file and run again to compare side by side.")


def main():
    st.set_page_config(page_title="Levisol Planning Tool", page_icon="🛢️",
                       layout="wide")
    ss = st.session_state

    with st.sidebar:
        st.markdown(f"<h2 style='color:{GREEN};margin-bottom:0'>Levisol</h2>"
                    f"<div style='color:{DARK};font-size:0.9rem'>Monthly production & "
                    "distribution planner</div>", unsafe_allow_html=True)
        st.divider()
        up = st.file_uploader("1 · Input workbook (.xlsx)", type=["xlsx"],
                              help="The clean tool workbook or the original "
                                   "case-format data file — both are read.")
        if up is not None:
            stage_input(up.getvalue(), up.name)
        if SAMPLE.exists() and st.button("…or load the bundled sample data",
                                         width="stretch"):
            stage_input(SAMPLE.read_bytes(), SAMPLE.name)
        st.divider()
        tl = st.slider("2 · Solver time cap (seconds)", 10, 180, 35, 5,
                       help="The best plan is usually found by ~20s. Raise this "
                            "for a deeper search on tough scenarios.")
        bench = st.toggle("Compare vs historical-routing benchmark", True)
        ready = "input_path" in ss
        ok = ready and not any(l == "FAIL" for l, _ in ss.get("val_issues", []))
        run = st.button("3 · ▶ Run plan", type="primary",
                        width="stretch", disabled=not ok)
        if ready:
            st.caption(f"Loaded: {ss.get('input_name', '')}")

    st.title("Balancing Act — Levisol supply chain planner")
    if not ready:
        st.markdown(
            "Upload the monthly input workbook to begin. The tool will **validate** "
            "the file, compute **inventory norms** (safety stock, reorder points, "
            "days of cover), and solve the least-cost **production & distribution "
            "plan** — including what not to supply when capacity runs out, and what "
            "that choice costs.")
        st.markdown("- Any plant can feed any hub; any hub can serve any CFA\n"
                    "- Production in 25 kl batches against per-line capacities\n"
                    "- Contractual SKUs are protected 10× harder than the rest\n"
                    "- If demand can't be met, the plan says what, where, and at "
                    "what penalty — it never just fails")
        return

    can_run = render_validation()
    if run and can_run:
        out_path = ss["input_path"].replace(".xlsx", "_out.xlsx")
        with st.spinner(f"Computing norms and solving (time cap {tl}s + benchmark)…"):
            res = run_all(ss["input_path"], output_path=out_path,
                          benchmark=bench, time_limit=tl)
        if not res["ok"]:
            st.error("The engine rejected the file:\n\n" +
                     "\n".join(f"- {m}" for l, m in res["issues"] if l == "FAIL"))
            return
        ss["result"] = res
        with open(out_path, "rb") as fh:
            ss["out_bytes"] = fh.read()

    if "result" in ss:
        render_results()
    elif can_run:
        st.info("Set the time cap and press **Run plan**.")


if not os.environ.get("LEVISOL_APP_TEST"):
    main()
