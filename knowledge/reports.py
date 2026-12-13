import time
from contextlib import closing

from . import query
from .analytics import DAY, DIMS, day

COUNTS = """
 coalesce(sum(n) FILTER(WHERE op='hit'),0) impressions,
 coalesce(sum(n) FILTER(WHERE op='hit' AND tracked),0) tracked_impressions,
 coalesce(sum(n) FILTER(WHERE op='hit' AND opened),0) opens,
 coalesce(sum(n) FILTER(WHERE op='read' AND state='ok'),0) reads,
 coalesce(sum(n) FILTER(WHERE op='read' AND state='ok' AND tracked=0),0) untracked_reads,
 coalesce(sum(n) FILTER(WHERE op='read' AND source='full'),0) full_reads,
 coalesce(sum(n) FILTER(WHERE op='read' AND source='section'),0) section_reads,
 coalesce(sum(n) FILTER(WHERE op='read' AND repeat),0) repeats,
 coalesce(sum(n) FILTER(WHERE op='resolve_target' AND state='ok'),0) lookups,
 coalesce(sum(n) FILTER(WHERE op='related' AND state='ok'),0) related,
 coalesce(sum(chars),0) characters,
 coalesce(sum(bytes) FILTER(WHERE op='read' AND state='ok'),0) response_bytes,
 max(at) FILTER(WHERE op='read' AND state='ok') last_read,
 count(distinct session) FILTER(WHERE op='read' AND state='ok') sessions,
 coalesce(sum(n) FILTER(WHERE state in ('staged','frozen','published','accepted','rejected','cancelled','superseded')),0) proposed,
 coalesce(sum(n) FILTER(WHERE state in ('staged','frozen')),0) drafts,
 coalesce(sum(n) FILTER(WHERE state='published'),0) in_review,
 coalesce(sum(n) FILTER(WHERE state='accepted'),0) accepted,
 coalesce(sum(n) FILTER(WHERE state='rejected'),0) rejected,
 coalesce(sum(n) FILTER(WHERE state='cancelled'),0) cancelled,
 coalesce(sum(n) FILTER(WHERE state='superseded'),0) superseded
"""


def report(store, index, days=30, project="", parent="", memory="all", now=None):
    now = now or time.time()
    if days < 0 or days > 36500 or memory not in ("owner", "agent", "all"):
        raise ValueError("Invalid period or origin")
    start = day(now - (days - 1) * DAY) if days else ""
    with closing(query.open_ro(store.path)) as db:
        db.execute("BEGIN")

        def rows(sql, params=()):
            return [dict(row) for row in db.execute(sql, params)]

        db.execute("CREATE TEMP TABLE scope(id TEXT PRIMARY KEY)")
        if parent:
            with closing(query.open_ro(index)) as con:
                hub = query._find_hub(con, parent)
                if not hub:
                    raise ValueError("Unknown or ambiguous parent")
                db.executemany(
                    "INSERT INTO scope SELECT id FROM notes WHERE path=?", con.execute(query._SUBTREE, (hub,))
                )
        else:
            db.execute("INSERT INTO scope SELECT id FROM notes")
        if memory != "all":
            db.execute("DELETE FROM scope WHERE id NOT IN (SELECT id FROM notes WHERE origin=?)", (memory,))
        db.execute(f"""CREATE TEMP VIEW history AS SELECT {DIMS},1 n,ms,bytes,chars,at,session FROM events
                       UNION ALL SELECT *,NULL FROM daily""")
        db.execute(
            """CREATE TEMP TABLE period AS SELECT * FROM history WHERE day>=? AND (?='' OR project=?)
                      AND (note IS NULL OR note IN scope)""",
            (start, project, project),
        )
        notes = rows(f"""SELECT path,origin,active,changed,notes.last_read AS ever_read,{COUNTS} FROM notes
                         LEFT JOIN period ON period.note=notes.id WHERE notes.id IN scope
                         AND (active OR period.note IS NOT NULL) GROUP BY notes.id ORDER BY reads DESC,impressions DESC,path""")
        active = [r for r in notes if r["active"]]
        for row in notes:
            row["never_read"] = bool(row["active"] and not row["ever_read"])
            row["noise"] = row["tracked_impressions"] >= 5 and not row["opens"]
            row["review"] = bool(row["active"] and row["reads"] >= 3 and row["changed"] <= now - 90 * DAY)
        library = {
            "indexed": len(active),
            "never_read": sum(r["never_read"] for r in active),
            "used": sum(bool(r["reads"]) for r in active),
            "noise": sum(r["noise"] for r in active),
            "review": sum(r["review"] for r in active),
            "reused_memory": sum(r["origin"] == "agent" and r["sessions"] > 1 for r in active),
        }
        totals = rows(f"SELECT {COUNTS} FROM period")[0]
        agents = rows(f"""SELECT client,version,device,model,{COUNTS},
                         coalesce(sum(n) FILTER(WHERE op='search' AND state='ok'),0) searches,
                         count(distinct session) AS conversations,
                         round(1.0*count(*) FILTER(WHERE op='read' AND state='ok' AND session IS NOT NULL)
                             /count(distinct session),2) reads_per_session,
                         round(1.0*coalesce(sum(chars) FILTER(WHERE session IS NOT NULL),0)/count(distinct session),1) chars_per_session
                         FROM period WHERE op!='status' GROUP BY client,version,device,model ORDER BY reads DESC""")
        search = rows("""SELECT coalesce(sum(n),0) searches,coalesce(sum(n*empty),0) empty,
                         coalesce(sum(n*tracked),0) tracked,coalesce(sum(n*opened),0) opened,
                         coalesce(sum(n*degraded),0) unavailable,round(sum(ms)/sum(n),2) mean_ms,
                         round(100.0*coalesce(sum(n*opened),0)/sum(n*tracked),1) opened_pct
                         FROM period WHERE op='search' AND state='ok' """)[0]
        search.update(
            rows("""SELECT round(1.0*sum(n*rank)/sum(n),2) mean_rank FROM period WHERE op='hit' AND opened""")[0]
        )
        search.update(
            rows("""SELECT round(1.0*sum(n*series)/sum(n),2) searches_before_read
                              FROM period WHERE op='read' AND series>0""")[0]
        )
        sources = rows("""SELECT source,sum(n) impressions,coalesce(sum(n*opened),0) opens,
                          round(1.0*sum(n*rank*opened)/sum(n*opened),2) mean_rank
                          FROM period WHERE op='hit' GROUP BY source ORDER BY impressions DESC,source""")
        trend = rows("""SELECT day,coalesce(sum(n) FILTER(WHERE op='search'),0) searches,
                        coalesce(sum(n) FILTER(WHERE op='read'),0) reads FROM period WHERE state='ok'
                        AND op IN ('read','search') GROUP BY day ORDER BY day""")
        projects = [
            r[0] for r in db.execute("SELECT DISTINCT project FROM history WHERE project IS NOT NULL ORDER BY project")
        ]
        if not days or days > 90:
            for row in [totals, *agents, *notes]:
                for field in ("sessions", "conversations", "reads_per_session", "chars_per_session"):
                    if field in row:
                        row[field] = None
            library["reused_memory"] = None
        return {
            "totals": totals,
            "library": library,
            "notes": notes,
            "agents": agents,
            "sources": sources,
            "search": search,
            "trend": trend,
            "projects": projects,
            "from": start,
            "through": day(now),
            "failures": dict(store.failures),
        }
