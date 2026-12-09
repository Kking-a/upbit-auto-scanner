"""PC-only recommendation policy update. No orders, network, or database writes.
Run with --apply in the Windows project folder; without it, run tests only.
Restart the notifier separately after applying and running its own self-test.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time

OLD = "grade='A' OR (grade='B' AND setup!='PC_volume' AND json_extract(data,'$.evidence.n')>=10 AND json_extract(data,'$.evidence.wins')>=0.6*json_extract(data,'$.evidence.n') AND json_extract(data,'$.evidence.avg')>=0.003)"
NEW = "grade='A' OR (grade='B' AND json_extract(data,'$.evidence.n')>=10 AND json_extract(data,'$.evidence.wins')>=0.5*json_extract(data,'$.evidence.n') AND json_extract(data,'$.evidence.avg')>=0.0015 AND coalesce(json_extract(data,'$.flow.phase'),'unknown')!='distribution_proxy')"
# Require fresh, unclosed positions; do not release stale previously blocked rows.
FRESH = " AND at BETWEEN ?-60 AND ? AND EXISTS (SELECT 1 FROM signals s WHERE s.id=grades.id AND s.status='active' AND s.first_hit=0)"
OLD_LINE = 'rows=db.execute("SELECT * FROM grades WHERE processed=0 AND ('+OLD+') ORDER BY at,id").fetchall()'
NEW_LINE = 'rows=db.execute("SELECT * FROM grades WHERE processed=0 AND ('+NEW+')'+FRESH+' ORDER BY at,id",(now,now)).fetchall()'

def patch(src):
    if NEW_LINE in src and OLD_LINE not in src:
        return src
    if src.count(OLD_LINE)!=1:
        raise RuntimeError("SOURCE MISMATCH: inspect current pc_grades.py before editing")
    updated=src.replace(OLD_LINE,NEW_LINE)
    updated=updated.replace('"PC_observation": "실시간 관찰",','"PC_observation": "실시간 관찰",\n    "PC_strong_accumulation": "강한 초기 매집형",',1) if '"PC_strong_accumulation":' not in updated else updated
    updated=updated.replace('else "추가 검증 중"','else "잠정 후보 · 추가 검증 중"',1)
    compile(updated,"pc_grades.py","exec")
    return updated

def selftest():
    db=sqlite3.connect(":memory:")
    db.executescript("CREATE TABLE grades(id TEXT,grade TEXT,setup TEXT,data TEXT,processed INT,at REAL); CREATE TABLE signals(id TEXT,status TEXT,first_hit INT);")
    now=1000
    def add(id,grade="B",setup="PC_volume",n=10,wins=5,avg=.0015,phase="accumulation_proxy",at=999,status="active",hit=0,processed=0):
        db.execute("INSERT INTO grades VALUES(?,?,?,?,?,?)",(id,grade,setup,json.dumps(dict(evidence=dict(n=n,wins=wins,avg=avg),flow=dict(phase=phase))),processed,at))
        db.execute("INSERT INTO signals VALUES(?,?,?)",(id,status,hit))
    add("volume"); add("strong",setup="PC_strong_accumulation")
    add("a",grade="A",n=0); add("few",n=9); add("loss",avg=-.001)
    add("low_win",wins=4); add("low_avg",avg=.00149); add("distribution",phase="distribution_proxy")
    add("stale",at=939); add("future",at=1001); add("stop",status="rebound")
    add("target",hit=1); add("sent",processed=1); add("c",grade="C")
    sql="SELECT id FROM grades WHERE processed=0 AND ("+NEW+")"+FRESH
    assert {r[0] for r in db.execute(sql,(now,now))}=={"volume","strong","a"}
    db.close()
    sample="def dispatch(db,now):\n    "+OLD_LINE+"\n"
    assert NEW_LINE in patch(sample) and patch(patch(sample))==patch(sample)
    print("POLICY SELF-TEST OK (synthetic cases only)")

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--apply",action="store_true")
    ap.add_argument("--folder",type=Path,default=Path.cwd())
    args=ap.parse_args()
    selftest()
    if not args.apply:
        return
    p=args.folder/"pc_grades.py"
    src=p.read_text(encoding="utf-8")
    updated=patch(src)
    if updated==src:
        print("ALREADY APPLIED"); return
    backup=p.with_name(p.name+"."+str(time.time_ns())+".bak")
    shutil.copy2(p,backup)
    tmp=p.with_name(p.name+".policy.tmp")
    try:
        tmp.write_text(updated,encoding="utf-8")
        compile(tmp.read_text(encoding="utf-8"),str(p),"exec")
        if p.read_text(encoding="utf-8")!=src:
            raise RuntimeError("Source changed during update")
        os.replace(tmp,p)
    finally:
        if tmp.exists(): tmp.unlink()
    print("POLICY PATCH OK; backup:",backup.name)
    print("Restart notifier only after running pc_live_notify.py --self-test")

if __name__=="__main__":
    main()
