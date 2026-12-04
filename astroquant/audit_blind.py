import json, hashlib, math
from pathlib import Path
from collections import Counter
p=Path(__file__).parent/"out_blind"
report=json.loads((p/"report.json").read_text())
assert [r["week"] for r in report["weeks"]]==list(range(1,13))
wins=Counter()
hashes={}
for r in report["weeks"]:
    f=p/f"week_{r['week']:02d}_picks.json"
    hashes[f.name]=hashlib.sha256(f.read_bytes()).hexdigest()
    picks=json.loads(f.read_text())
    assert set(picks)=={"astro","control"}
    for lineup in picks.values():
        assert len(lineup)==7 and len({x["player_id"] for x in lineup})==7
        c=Counter(x["position"] for x in lineup)
        assert c["QB"]==1 and c["RB"]>=2 and c["WR"]>=2 and c["TE"]>=1
        assert set(c)<= {"QB","RB","WR","TE"}
    a,b=r["scores"]["astro"],r["scores"]["control"]
    assert math.isfinite(a) and math.isfinite(b)
    winner="astro" if a>b else "control" if b>a else "tie"
    assert winner==r["winner"]
    wins[winner]+=1
assert all(wins[k]==report["wins"][k] for k in ["astro","control","tie"])
out={"artifact_consistency":"PASS","wins":dict(wins),"sha256":hashes,"not_certified":["point-in-time roster availability","independent score reconstruction","full-model statistical significance","prospective prediction timestamps"]}
(p/"audit.json").write_text(json.dumps(out,indent=2))
print(json.dumps(out,indent=2))
