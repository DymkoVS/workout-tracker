#!/usr/bin/env python3
"""Runs on EU VPS (cron, every hour).

Exports Vladimir's completed workouts from Atlas SQLite to
/opt/workout-obsidian/workouts.json. Sessions captured fact-first can have no
structured exercises; their original Telegram text is exported as ``notes``.

Deploy:
  cat scripts/server_export.py | ssh root@89.127.216.143 "cat > /opt/workout-obsidian/export.py"
  ssh root@89.127.216.143 "crontab -l | { cat; echo '0 * * * * python3 /opt/workout-obsidian/export.py >> /opt/workout-obsidian/export.log 2>&1'; } | crontab -"
"""

import json
import os
import sqlite3
from pathlib import Path

ATLAS_DB = Path(os.getenv("ATLAS_DB", "/opt/atlas/data/coach.db"))
CLIENT_LOGIN = os.getenv("ATLAS_CLIENT_LOGIN", "Vladimir")
OUTPUT = Path("/opt/workout-obsidian/workouts.json")


def main():
    uri = f"file:{ATLAS_DB}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=20)
    conn.row_factory = sqlite3.Row
    sessions = conn.execute(
        """SELECT ps.id, ps.label, ps.date, COALESCE(g.name,'') gym,
                  ps.source_system
           FROM planned_sessions ps
           JOIN clients c ON c.id = ps.client_id
           LEFT JOIN gyms g ON g.id = ps.gym_id
          WHERE c.login = ? AND ps.status = 'done'
          ORDER BY ps.date, ps.id""",
        (CLIENT_LOGIN,),
    ).fetchall()

    workouts = []
    for session in sessions:
        set_rows = conn.execute(
            """SELECT ss.order_num,
                      COALESCE(NULLIF(ss.display_name,''), e.name) exercise_name,
                      st.weight, COALESCE(st.reps,0) reps
                 FROM session_slots ss
                 JOIN exercises e ON e.id = ss.exercise_id
                 JOIN sets st ON st.session_slot_id = ss.id AND st.done = 1
                WHERE ss.planned_session_id = ?
                ORDER BY ss.order_num, st.set_num, st.id""",
            (session["id"],),
        ).fetchall()
        by_order = {}
        for row in set_rows:
            order = int(row["order_num"])
            by_order.setdefault(
                order,
                {"name": row["exercise_name"].replace("×", "х"), "sets": []},
            )
            weight = "" if row["weight"] is None else f"{row['weight']:g}"
            by_order[order]["sets"].append([weight, int(row["reps"])])

        comments = conn.execute(
            """SELECT body FROM session_comments
                WHERE planned_session_id = ? ORDER BY id""",
            (session["id"],),
        ).fetchall()
        workouts.append(
            {
                "id": str(session["id"]),
                "title": session["label"],
                "date": session["date"],
                "gym": session["gym"],
                "source_system": session["source_system"],
                "notes": "\n\n".join(row["body"] for row in comments),
                "exercises": [by_order[k] for k in sorted(by_order)],
            }
        )
    conn.close()

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(workouts, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.rename(OUTPUT)  # atomic on same filesystem
    print(f"Exported {len(workouts)} Atlas workouts → {OUTPUT}")


if __name__ == "__main__":
    main()
