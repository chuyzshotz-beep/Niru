import season_2026 as s
import pandas as pd
import numpy as np
import json
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_squared_error
from pathlib import Path
OUT=Path(__file__).parent/"out_blind"
def main():
    OUT.mkdir(exist_ok=True)
    players,games,stats,assets=s.get_data()
    score=s.choose_col(stats,["fantasy_points_ppr"])
    ident=s.choose_col(stats,["player_id","gsis_id"])
    team=s.choose_col(stats,["recent_team","team"])
    pos=s.choose_col(stats,["position","position_group"])
    reg=stats[stats.season_type.eq("REG")].copy() if "season_type" in stats else stats.copy()
    hist=reg[reg.season<=2025].copy()
    df,_=s.build_features(players,games,hist)
    base=["week","age","prev_points","prior_3","prior_5","prior_games"]+[f"pos_{p}" for p in ["QB","RB","WR","TE"]]
    train=df.season<=2023
    val=df.season.between(2024,2025)
    models={}
    for name,cols in [("control",base),("astro",base+[c for c in df if c.startswith("sweep_")])]:
        avg=df.loc[train,cols].mean(); sd=df.loc[train,cols].std().replace(0,1).fillna(1)
        X=(df[cols]-avg)/sd; y=df.target
        alpha=min((mean_squared_error(y[val],Ridge(alpha=a).fit(X[train],y[train]).predict(X[val])),a) for a in [10.,100.,1000.,10000.])[1]
        models[name]=(cols,avg,sd,Ridge(alpha=alpha).fit(X[train|val],y[train|val]))
    schedule=s.utc_kickoffs(games)
    reports=[]
    for w in range(1,13):
        past=reg[(reg.season<2026)|((reg.season==2026)&(reg.week<w))].copy()
        assert not ((past.season==2026)&(past.week>=w)).any()
        # Prior-observed pool only: no current-week participation or roster lookup.
        recent=past[(past.season==2026)|((past.season==2025)&(past.week>=14))]
        pool=recent.sort_values(["season","week"]).drop_duplicates(ident,keep="last")
        pool=pool[pool[pos].isin(["QB","RB","WR","TE"])]
        teams=set(schedule[(schedule.season==2026)&(schedule.week==w)].team)
        pool=pool[pool[team].isin(teams)].copy()
        pool["season"]=2026;pool["week"]=w;pool[score]=0.
        # Placeholder is never an observed outcome or model feature; shift uses prior rows only.
        features,_=s.build_features(players,games,pd.concat([past,pool],ignore_index=True))
        candidates=features[(features.season==2026)&(features.week==w)].copy()
        assert candidates.player_id.is_unique
        lineups={}
        for name,(cols,avg,sd,model) in models.items():
            candidates[name]=model.predict((candidates[cols]-avg)/sd)
            ranked=candidates.sort_values([name,"player_id"],ascending=[False,True])
            selected=pd.concat([ranked[ranked.position==p].head(n) for p,n in [("QB",1),("RB",2),("WR",2),("TE",1)]])
            flex=ranked[ranked.position.isin(["RB","WR","TE"])&~ranked.player_id.isin(selected.player_id)].head(1)
            selected=pd.concat([selected,flex])
            assert len(selected)==7 and selected.player_id.is_unique
            lineups[name]=selected[["player_id","position",name]].to_dict("records")
        # Persist selections before accessing current-week scores.
        (OUT/f"week_{w:02d}_picks.json").write_text(json.dumps(lineups,indent=2))
        actual=reg[(reg.season==2026)&(reg.week==w)]
        if actual.empty: raise RuntimeError(f"Missing outcome week {w}")
        points=actual.groupby(ident)[score].sum()
        totals={n:sum(float(points.get(p["player_id"],0)) for p in picks) for n,picks in lineups.items()}
        row={"week":w,"pool":len(candidates),"scores":totals,"winner":"astro" if totals["astro"]>totals["control"] else "control" if totals["astro"]<totals["control"] else "tie"}
        reports.append(row); print(json.dumps(row),flush=True)
    report={"weeks":reports,"wins":{n:sum(r["winner"]==n for r in reports) for n in ["astro","control","tie"]},"sources":assets,"limitations":"Prior-observed pool, last known team, no current roster or injury snapshots; absent stat rows scored zero for fantasy contest only, not imputed observations. Shared unrestricted player pool, PPR skill positions only, no kicker/DST, not actual league wins. Retrospective reconstruction, not timestamped live predictions."}
    (OUT/"report.json").write_text(json.dumps(report,indent=2));print(json.dumps(report),flush=True)
if __name__=="__main__":main()
