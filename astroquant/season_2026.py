#!/usr/bin/env python3
"""NIRU AstroQuant: real-data NFL fantasy backtest. No astrology-performance edge assumed."""
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests
import swisseph as swe
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OUTPUT = ROOT / "out_2026"
YEARS = range(2016, 2027)
BASE = "https://github.com/nflverse/nflverse-data/releases/download"
API = "https://api.github.com/repos/nflverse/nflverse-data/releases/tags"
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "niru-astroquant-research/0.1"
PLANETS = [swe.SUN, swe.MOON, swe.MERCURY, swe.VENUS, swe.MARS, swe.JUPITER, swe.SATURN, swe.URANUS, swe.NEPTUNE, swe.PLUTO]


def download_release(tag, name, manifests):
    DATA.mkdir(parents=True, exist_ok=True)
    dest = DATA / name
    if tag not in manifests:
        response = SESSION.get(f"{API}/{tag}", timeout=40)
        response.raise_for_status()
        manifests[tag] = {a["name"]: a for a in response.json()["assets"]}
    asset = manifests[tag].get(name)
    if asset is None:
        raise RuntimeError(f"Asset absent from official release {tag}: {name}")
    digest = str(asset.get("digest", ""))
    size = int(asset["size"])
    def verified():
        if not dest.exists() or dest.stat().st_size != size:
            return False
        if digest.startswith("sha256:"):
            h = hashlib.sha256()
            with dest.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            return h.hexdigest() == digest.split(":", 1)[1]
        return True
    if not verified():
        url = asset["browser_download_url"]
        tmp = dest.with_suffix(dest.suffix + ".part")
        for attempt in range(3):
            try:
                with SESSION.get(url, timeout=(20, 120), stream=True) as r:
                    r.raise_for_status()
                    with tmp.open("wb") as f:
                        for piece in r.iter_content(chunk_size=1024 * 1024):
                            if piece:
                                f.write(piece)
                tmp.replace(dest)
                if not verified():
                    raise RuntimeError(f"Downloaded bytes failed size/digest check: {name}")
                break
            except Exception:
                tmp.unlink(missing_ok=True)
                dest.unlink(missing_ok=True)
                if attempt == 2:
                    raise
                time.sleep(attempt + 1)
    return {"file": name, "bytes": size, "sha256": digest, "url": asset["browser_download_url"]}


def get_data():
    manifests = {}
    records = [download_release("players", "players.csv", manifests),
               download_release("schedules", "games.csv", manifests)]
    for year in YEARS:
        records.append(download_release("stats_player", f"stats_player_week_{year}.csv", manifests))
    players = pd.read_csv(DATA / "players.csv", low_memory=False)
    games = pd.read_csv(DATA / "games.csv", low_memory=False)
    frames = [pd.read_csv(DATA / f"stats_player_week_{year}.csv", low_memory=False) for year in YEARS]
    return players, games, pd.concat(frames, ignore_index=True), records


def choose_col(frame, candidates):
    for name in candidates:
        if name in frame.columns:
            return name
    raise RuntimeError(f"None of required columns {candidates} in {frame.columns.tolist()}")


def utc_kickoffs(games):
    g = games.copy()
    season_col = choose_col(g, ["season"])
    week_col = choose_col(g, ["week"])
    date_col = choose_col(g, ["gameday", "game_date", "game_day"])
    time_col = choose_col(g, ["gametime", "game_time"])
    home_col = choose_col(g, ["home_team"])
    away_col = choose_col(g, ["away_team"])
    if "game_type" in g.columns:
        g = g.loc[g["game_type"].astype(str).eq("REG")].copy()
    dt = pd.to_datetime(g[date_col].astype(str) + " " + g[time_col].astype(str), errors="coerce")
    g["kickoff_utc"] = dt.dt.tz_localize("America/New_York", ambiguous="NaT", nonexistent="NaT").dt.tz_convert("UTC")
    cols = [season_col, week_col, home_col, away_col, "kickoff_utc"]
    g = g.loc[g["kickoff_utc"].notna(), cols].copy()
    home = g[[season_col, week_col, home_col, "kickoff_utc"]].rename(columns={season_col:"season", week_col:"week", home_col:"team"})
    away = g[[season_col, week_col, away_col, "kickoff_utc"]].rename(columns={season_col:"season", week_col:"week", away_col:"team"})
    result = pd.concat([home, away], ignore_index=True)
    result["team"] = result["team"].astype(str)
    result["season"] = pd.to_numeric(result["season"], errors="coerce")
    result["week"] = pd.to_numeric(result["week"], errors="coerce")
    if result.duplicated(["season", "week", "team"]).any():
        raise RuntimeError("Ambiguous schedule: more than one kickoff for same team/week")
    return result


def player_birthdates(players):
    p = players.copy()
    id_col = choose_col(p, ["gsis_id", "player_id", "gsis_it_id"])
    birth_col = choose_col(p, ["birth_date", "birthdate", "birthDate"])
    p["player_id"] = p[id_col].astype(str).str.strip()
    p["birth_dt"] = pd.to_datetime(p[birth_col], errors="coerce", utc=True)
    p = p.loc[p["birth_dt"].notna() & p["player_id"].notna(), ["player_id", "birth_dt"]]
    # Birth dates can be duplicated in roster data, but conflicting dates are not safe to use.
    counts = p.groupby("player_id")["birth_dt"].nunique()
    p = p.loc[~p["player_id"].isin(counts[counts > 1].index)].drop_duplicates("player_id")
    return p


def julday(ts):
    t = ts.to_pydatetime()
    hour = t.hour + t.minute / 60 + t.second / 3600
    return swe.julday(t.year, t.month, t.day, hour)


def longitude(jd, planet):
    result, flags = swe.calc_ut(jd, planet)
    return float(result[0]) % 360.0


def build_features(players, games, stats):
    s = stats.copy()
    required = ["season", "week"]
    if not set(required).issubset(s.columns):
        raise RuntimeError("Player weekly data missing season and week")
    id_col = choose_col(s, ["player_id", "gsis_id"])
    team_col = choose_col(s, ["recent_team", "team"])
    score_col = choose_col(s, ["fantasy_points_ppr", "fantasy_points"])
    pos_col = choose_col(s, ["position", "position_group"])
    if "season_type" in s.columns:
        s = s.loc[s["season_type"].astype(str).eq("REG")].copy()
    s = s.loc[s[pos_col].isin(["QB", "RB", "WR", "TE"])].copy()
    s["player_id"] = s[id_col].astype(str).str.strip()
    s["team"] = s[team_col].astype(str).str.strip()
    s["position"] = s[pos_col].astype(str)
    s["season"] = pd.to_numeric(s["season"], errors="coerce")
    s["week"] = pd.to_numeric(s["week"], errors="coerce")
    s["target"] = pd.to_numeric(s[score_col], errors="coerce")
    s = s.loc[s["target"].notna()].copy()
    s = s.merge(utc_kickoffs(games), on=["season", "week", "team"], how="left", validate="many_to_one")
    s = s.merge(player_birthdates(players), on="player_id", how="left", validate="many_to_one")
    audit = {"initial_scored_player_weeks": int(len(s)),
             "missing_kickoff": int(s["kickoff_utc"].isna().sum()),
             "missing_birthdate": int(s["birth_dt"].isna().sum())}
    s = s.loc[s["kickoff_utc"].notna() & s["birth_dt"].notna()].copy()
    s = s.loc[(s["season"] >= 2016) & (s["season"] <= 2026)]
    s = s.loc[s["kickoff_utc"] >= s["birth_dt"]]
    if len(s) < 10000:
        raise RuntimeError(f"Only {len(s)} matched historical player-weeks; insufficient coverage; audit {audit}")
    # Past performances may only enter features via shift(1): never use current week's fantasy points.
    s = s.sort_values(["player_id", "season", "week"])
    grouped = s.groupby("player_id", sort=False)["target"]
    s["prev_points"] = grouped.shift(1)
    s["prior_3"] = grouped.transform(lambda x: x.shift(1).rolling(3, min_periods=1).mean())
    s["prior_5"] = grouped.transform(lambda x: x.shift(1).rolling(5, min_periods=1).mean())
    s["prior_games"] = s.groupby("player_id").cumcount()
    # Exclude player first appearances; they have no performance history.
    s = s.loc[s["prior_games"] >= 1].copy()
    if s.empty:
        raise RuntimeError("No rows with prior player performance")
    # Genuine astronomical positions: natal Sun is approximate (no birth time).
    birth_days = s["birth_dt"].dt.normalize().unique()
    sun_lookup = {}
    for day in birth_days:
        stamp = pd.Timestamp(day).tz_localize("UTC") if pd.Timestamp(day).tzinfo is None else pd.Timestamp(day)
        stamp = stamp + pd.Timedelta(hours=12)
        sun_lookup[pd.Timestamp(day)] = longitude(julday(stamp), swe.SUN)
    s["natal_sun"] = s["birth_dt"].dt.normalize().map(sun_lookup)
    s["natal_sign"] = np.floor(s["natal_sun"].to_numpy(dtype=float) / 30).astype(int)
    kickoffs = s["kickoff_utc"].drop_duplicates().sort_values()
    longitudes = {}
    for kick in kickoffs:
        jd = julday(kick)
        longitudes[kick] = [longitude(jd, planet) for planet in PLANETS]
    planets = np.array([longitudes[k] for k in s["kickoff_utc"]], dtype=float)
    natal = s["natal_sun"].to_numpy(dtype=float)
    # Relative angles and lunar phase are continuous rather than subjective interpretations.
    for i, planet in enumerate(PLANETS):
        rad = np.deg2rad(planets[:, i])
        s[f"planet_sin_{i}"] = np.sin(rad)
        s[f"planet_cos_{i}"] = np.cos(rad)
        aspect = np.deg2rad((planets[:, i] - natal) % 360)
        s[f"aspect_cos_{i}"] = np.cos(aspect)
    phase = np.deg2rad((planets[:, 1] - planets[:, 0]) % 360)
    s["lunar_phase_sin"] = np.sin(phase)
    s["lunar_phase_cos"] = np.cos(phase)
    s["age"] = (s["kickoff_utc"] - s["birth_dt"]).dt.total_seconds() / (86400 * 365.2425)
    for pos in ["QB", "RB", "WR", "TE"]:
        s[f"pos_{pos}"] = (s["position"] == pos).astype(int)
    for sign in range(12):
        s[f"natal_sign_{sign}"] = (s["natal_sign"] == sign).astype(int)
    audit["matched_with_prior_performance"] = int(len(s))
    audit["birthdate_join_rate"] = float(1 - audit["missing_birthdate"] / max(1, audit["initial_scored_player_weeks"]))
    audit["schedule_join_rate"] = float(1 - audit["missing_kickoff"] / max(1, audit["initial_scored_player_weeks"]))
    # Uniform UTC-day sensitivity grid, not observed birth times.
    lookup = {}
    for day in birth_days:
        stamp = pd.Timestamp(day)
        jd = julday(stamp)
        angles = np.array([[longitude(jd + k/96, p) for p in PLANETS] for k in range(96)])
        z = np.exp(1j*np.deg2rad(angles))
        lookup[stamp] = z.mean(axis=0)
    natal_grid = np.array([lookup[d] for d in s["birth_dt"].dt.normalize()])
    for i in range(len(PLANETS)):
        for j in range(len(PLANETS)):
            rel = np.exp(1j*np.deg2rad(planets[:,i])) * np.conj(natal_grid[:,j])
            s[f"sweep_cos_{i}_{j}"] = rel.real
            s[f"sweep_sin_{i}_{j}"] = rel.imag
    return s, audit


def run_models(df, permutations=1000):
    train = df["season"] <= 2021
    val = df["season"].between(2022, 2023)
    test = df["season"].between(2024, 2025)
    if min(train.sum(), val.sum(), test.sum()) < 2000:
        raise RuntimeError(f"Insufficient chronological split: train={train.sum()} val={val.sum()} test={test.sum()}")
    baseline = ["week", "age", "prev_points", "prior_3", "prior_5", "prior_games"] + [f"pos_{p}" for p in ["QB", "RB", "WR", "TE"]]
    zodiac = [f"natal_sign_{i}" for i in range(12)]
    moon = ["lunar_phase_sin", "lunar_phase_cos"]
    transit = [f"planet_{t}_{i}" for i in range(len(PLANETS)) for t in ["sin", "cos"]]
    aspects = [f"aspect_cos_{i}" for i in range(len(PLANETS))]
    models = {"Q01_conventional":baseline,
              "Q02_baseline_zodiac":baseline+zodiac,
              "Q03_baseline_lunar":baseline+moon,
              "Q04_baseline_transits":baseline+transit,
              "Q05_baseline_natal_aspects":baseline+aspects,
              "Q06_astro_only":zodiac+moon+transit+aspects,
              "Q07_hybrid_all":baseline+zodiac+moon+transit+aspects}
    models["Q09_birth_time_sweep"] = baseline + [c for c in df.columns if c.startswith("sweep_")]
    # Fit all preprocessors on training only; validate penalty before touching held-out years.
    results = {}
    predictions = {}
    for name, cols in models.items():
        frame = df[cols].replace([np.inf, -np.inf], np.nan)
        means = frame.loc[train, :].median(numeric_only=True).fillna(0.0)
        filled = frame.fillna(means).fillna(0.0)
        avg = filled.loc[train].mean()
        std = filled.loc[train].std().replace(0, 1.0).fillna(1.0)
        X = ((filled - avg) / std).to_numpy(dtype=float)
        y = df["target"].to_numpy(dtype=float)
        best = None
        for alpha in [10.0, 100.0, 1000.0, 10000.0]:
            model = Ridge(alpha=alpha)
            model.fit(X[train], y[train])
            candidate = mean_squared_error(y[val], model.predict(X[val]))
            if best is None or candidate < best[0]:
                best = (candidate, alpha)
        model = Ridge(alpha=best[1])
        # Training set includes validation only after choosing hyperparameters.
        fit_mask = train | val
        model.fit(X[fit_mask], y[fit_mask])
        pred = model.predict(X[test])
        predictions[name] = pred
        results[name] = {"validation_mse":round(float(best[0]), 5),
                         "chosen_regularization":best[1],
                         "test_rmse":round(float(np.sqrt(mean_squared_error(y[test], pred))), 5),
                         "test_mae":round(float(mean_absolute_error(y[test], pred)), 5),
                         "test_sample_size":int(test.sum())}
    control = results["Q01_conventional"]["test_rmse"]
    for key, item in results.items():
        item["test_rmse_improvement_vs_control"] = round(control - item["test_rmse"], 5)
    # Q08: placebo test for natal zodiac's association with baseline test residuals.
    # Permute zodiac labels at player level, keeping each player's weeks together.
    rng = np.random.default_rng(20261203)
    test_df = df.loc[test, ["player_id", "natal_sign"]].copy()
    residual = df.loc[test, "target"].to_numpy(dtype=float) - predictions["Q01_conventional"]
    unique = test_df.drop_duplicates("player_id")
    original_ids = unique["player_id"].to_numpy()
    original_signs = unique["natal_sign"].to_numpy(dtype=int)
    indices = pd.Series(np.arange(len(original_ids)), index=original_ids)
    player_index = test_df["player_id"].map(indices).to_numpy(dtype=int)
    def sign_stat(labels):
        sums = np.bincount(labels, weights=residual, minlength=12)
        counts = np.bincount(labels, minlength=12)
        overall = residual.mean()
        return float(np.sum(counts * (np.divide(sums, counts, out=np.zeros(12), where=counts>0) - overall)**2) / len(residual))
    observed = sign_stat(original_signs[player_index])
    exceed = 0
    for _ in range(permutations):
        shuffled = rng.permutation(original_signs)
        exceed += sign_stat(shuffled[player_index]) >= observed
    results["Q08_zodiac_placebo_test"] = {"permutations":permutations,
                                         "observed_between_sign_residual_variance":round(observed, 7),
                                         "permutation_p_value":round((exceed+1)/(permutations+1), 6),
                                         "scope":"Natal zodiac residual association only; not a permutation test of full hybrid model"}
    return results, {"training_rows":int(train.sum()),"validation_rows":int(val.sum()),"test_rows":int(test.sum())}


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    players,games,stats,assets=get_data()
    df,audit=build_features(players,games,stats)
    train=df.season<=2023
    val=df.season.between(2024,2025)
    test=(df.season==2026)&(df.week<=12)
    if not test.any(): raise RuntimeError("No completed 2026 player weeks")
    base=["week","age","prev_points","prior_3","prior_5","prior_games"]+[f"pos_{p}" for p in ["QB","RB","WR","TE"]]
    y=df.target.to_numpy()
    out=df.loc[test,["player_id","position","week","target"]].copy()
    for name,cols in [("control",base),("astro",base+[c for c in df if c.startswith("sweep_")])]:
        x=df[cols]
        avg=x.loc[train].mean()
        sd=x.loc[train].std().replace(0,1).fillna(1)
        X=((x-avg)/sd).to_numpy()
        best=min((mean_squared_error(y[val],Ridge(alpha=a).fit(X[train],y[train]).predict(X[val])),a) for a in [10.,100.,1000.,10000.])
        m=Ridge(alpha=best[1]).fit(X[train|val],y[train|val])
        out[name]=m.predict(X[test])
    rows=[]
    for week,g in out.groupby("week"):
        row={"week":int(week),"n":len(g)}
        for name in ["control","astro"]:
            row[name+"_mae"]=float(mean_absolute_error(g.target,g[name]))
            row[name+"_rmse"]=float(np.sqrt(mean_squared_error(g.target,g[name])))
        row["winner_mae"]="astro" if row["astro_mae"]<row["control_mae"] else "control" if row["astro_mae"]>row["control_mae"] else "tie"
        rows.append(row)
    report={"weeks":rows,"astro_week_wins":sum(r["winner_mae"]=="astro" for r in rows),"control_week_wins":sum(r["winner_mae"]=="control" for r in rows),"overall_mae":{n:float(mean_absolute_error(out.target,out[n])) for n in ["control","astro"]},"audit":audit,"sources":assets,"limitation":"Retrospective conditional on players with recorded weekly stats, not fantasy matchup wins; no historical roster or pregame availability snapshots. UTC birth-day approximation. Model frozen before 2026; prior observed weeks update features."}
    out.to_csv(OUTPUT/"predictions.csv",index=False)
    (OUTPUT/"report.json").write_text(json.dumps(report,indent=2))
    print(json.dumps(report,indent=2))
if __name__=="__main__": main()
