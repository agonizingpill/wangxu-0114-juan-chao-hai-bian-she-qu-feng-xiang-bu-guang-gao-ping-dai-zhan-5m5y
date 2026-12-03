"""Seed the fictional bayside cloth stage, site limits, weather and historical outcomes."""
from runtime.errors import BusinessError

from domain import position_ranking, shore_map, stage_handoffs, wind_windows

CLOTH="HARBOR-01"
TIME=26500
FAVORED="SHELL-SCREEN"
PLACES=(
    ("SHELL-SCREEN","WEST-BANK","贝棚主位",90,24,"baffle","backdrop","rail",9),
    ("SHELL-CORNER","WEST-BANK","贝棚角位",90,10,"open","backdrop","rail",5),
    ("TIDE-LANE","EAST-QUAY","潮阶备场",95,32,"baffle","backdrop","rail",7),
    ("TIDE-ARROW","EAST-QUAY","潮阶路签",10,40,"open","directional","stand",6),
)


def seed(conn):
    for key,sector,label,heading,capacity,shelter,purpose,rig,success in PLACES:
        conn.execute("INSERT OR IGNORE INTO shore_positions VALUES(?,?,?,?,?,?,'ready',1)",
                     (key,sector,label,heading,capacity,shelter))
        conn.execute("INSERT OR IGNORE INTO post_uses VALUES(?,?)",(key,purpose))
        conn.execute("INSERT OR IGNORE INTO position_rigs VALUES(?,?)",(key,rig))
        conn.executemany("INSERT OR IGNORE INTO stage_observations VALUES(?,?,?,?,?,?)",
            [(f"ARCH-{key}-{ix}",key,purpose,16000+ix*530,6+ix%3,int(ix<success)) for ix in range(10)],
        )
    for row in (("WX-W1","WEST-BANK",27000,33000,25000,90,8,1),
                ("WX-E1","EAST-QUAY",27000,33000,25000,90,9,1)):
        conn.execute("INSERT OR IGNORE INTO wind_bulletins VALUES(?,?,?,?,?,?,?,?)",row)
    conn.execute("INSERT OR IGNORE INTO wind_cloths VALUES(?, 'backdrop',14,8,'rail','stored',1)",(CLOTH,))
    conn.execute("INSERT OR IGNORE INTO wind_cloths VALUES('HARBOR-02','backdrop',13,7,'rail','stored',1)")
    conn.execute("INSERT OR IGNORE INTO wind_cloths VALUES('WAY-ARROW','directional',11,6,'stand','held',1)")
    conn.execute("INSERT OR IGNORE INTO cloth_checks VALUES('WEAVE-CHECK',?,25200,'rail',1,1)",(CLOTH,))
    conn.execute("INSERT OR IGNORE INTO cloth_checks VALUES('WEAVE-CHECK-2','HARBOR-02',25200,'rail',1,1)")
    return {"registered_points":len(PLACES),"archives":40,"current_wind_windows":2}


def docket_form(key="SHOW-28000",crowd=18):
    return {"docket":key,"cloth":CLOTH,"starts":28000,"ends":30000,"crowd":crowd,"origin_sector":"WEST-BANK"}


def witness_form(dest="TIDE-LANE",bulletin="WX-E1",key="SHOW-28000",evidence="FIELD-NOTE"):
    return {"docket":key,"destination":dest,"bulletin":bulletin,"witness":evidence,"observed":26300,
            "fitting_purpose":"backdrop","verified_available":True}


def demo(conn):
    entry=stage_handoffs.open_docket(conn,docket_form())
    ahead=position_ranking.reflow(conn,{"docket":entry["code"],"quote":"FIRST-RUN","as_of":TIME,"limit":5})
    shore_map.obstruction(conn,{"code":"UNPLANNED","position":FAVORED,"starts":27600,"ends":30200,"occupants":10})
    stale=position_ranking.compare_quote(conn,{"quote":"FIRST-RUN","as_of":TIME})
    active=position_ranking.reflow(conn,{"docket":entry["code"],"quote":"REVISION-RUN","as_of":TIME,"limit":5})
    stage_handoffs.attest(conn,witness_form())
    blocked=""
    try:
        stage_handoffs.sign(conn,{"signature":"FIRST-SIGN","quote":ahead["quote"],"destination":"TIDE-LANE",
                                 "as_of":TIME,"witness":"FIELD-NOTE"})
    except BusinessError as exc:
        blocked=str(exc)
    signed=stage_handoffs.sign(conn,{"signature":"FINAL-SIGN","quote":active["quote"],"destination":"TIDE-LANE",
                                     "as_of":TIME,"witness":"FIELD-NOTE"})
    performed=stage_handoffs.close(conn,{"docket":entry["code"],"happened":30000,"reference":"REAL-STAGE",
                                          "turnout":17,"retained":True})
    return {"before":ahead["options"],"changed":stale["removed"],"stale_guard":blocked,
            "signed":signed,"feedback":performed}


def batch_demo(conn):
    """Joint plan for two same-window shows, an on-site sign-off and a wind reshuffle."""
    from domain import batch
    first=stage_handoffs.open_docket(conn,docket_form("BATCH-A",crowd=12))
    second=stage_handoffs.open_docket(conn,{
        "docket":"BATCH-B","cloth":"HARBOR-02","starts":28000,"ends":30000,
        "crowd":12,"origin_sector":"WEST-BANK",
    })
    planned=batch.create_plan(conn,{
        "plan":"JOINT-1","as_of":TIME,"limit":5,"dockets":["BATCH-A","BATCH-B"],
    })
    line_a=next(row for row in planned["reservations"] if row["docket"]=="BATCH-A")
    stage_handoffs.attest(conn,{
        "docket":"BATCH-A","destination":line_a["destination"],"bulletin":line_a["bulletin"],
        "witness":"JOINT-NOTE-A","observed":26300,"fitting_purpose":"backdrop","verified_available":True,
    })
    confirmed=batch.confirm_reservation(conn,{
        "plan":"JOINT-1","docket":"BATCH-A","signature":"JOINT-SIGN-A",
        "witness":"JOINT-NOTE-A","as_of":TIME,
    })
    # A new gust ceiling makes one sector unable to hold the cloth safely.
    signed_sector=next(row["sector"] for row in shore_map.public_map(conn,{})["positions"]
                       if row["code"]==line_a["destination"])
    wind_windows.add(conn,{
        "bulletin":"WX-RESHUFFLE","sector":signed_sector,"starts":27000,"ends":33000,
        "observed":26400,"direction":0,"gust":15,"previous_version":1,
    })
    revised=batch.reshuffle(conn,{
        "plan":"JOINT-1","new_plan":"JOINT-2","as_of":26450,"limit":5,
    })
    return {"opened":[first["code"],second["code"]],"joint_plan":planned,
            "signed_off":confirmed,"after_wind":revised}
