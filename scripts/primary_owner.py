"""One-time ownership snapshot. Stop API writes first. Never import app.database."""
import os
import sys

from sqlalchemy import create_engine, inspect, text

GROUPS = """
SELECT d.dog_id, COUNT(DISTINCT t.handler_id) AS n,
       CASE WHEN COUNT(DISTINCT t.handler_id)=1 THEN MIN(t.handler_id) END AS sole
FROM dogs d LEFT JOIN teams t ON d.dog_id=t.dog_id GROUP BY d.dog_id
"""


def preview(c):
    broken = c.scalar(text("""SELECT COUNT(*) FROM teams t
        LEFT JOIN handlers h ON h.handler_id=t.handler_id
        LEFT JOIN users u ON u.user_id=h.user_id
        LEFT JOIN dogs d ON d.dog_id=t.dog_id
        WHERE h.handler_id IS NULL OR d.dog_id IS NULL OR u.user_id IS NULL"""))
    if broken:
        raise RuntimeError("Broken team references")
    return tuple(c.execute(text(f"""SELECT COUNT(*), COUNT(sole),
        COUNT(CASE WHEN n>1 THEN 1 END), COUNT(CASE WHEN n=0 THEN 1 END)
        FROM ({GROUPS}) summary""")).one())


def schema(c):
    mysql = c.dialect.name == "mysql"
    if "primary_handler_id" not in {x["name"] for x in inspect(c).get_columns("dogs")}:
        suffix = (", ADD INDEX ix_dogs_primary_handler_id (primary_handler_id), "
                  "ADD CONSTRAINT fk_primary_handler FOREIGN KEY(primary_handler_id) "
                  "REFERENCES handlers(handler_id) ON DELETE RESTRICT" if mysql else
                  " REFERENCES handlers(handler_id) ON DELETE RESTRICT")
        c.exec_driver_sql("ALTER TABLE dogs ADD COLUMN primary_handler_id INTEGER NULL" + suffix)
    if not any(f["constrained_columns"] == ["primary_handler_id"] and
               f["referred_table"] == "handlers" for f in inspect(c).get_foreign_keys("dogs")):
        raise RuntimeError("Missing primary handler constraint")
    auto = "AUTO_INCREMENT" if mysql else ""
    c.exec_driver_sql(f"""CREATE TABLE IF NOT EXISTS dog_ownership_events (
        event_id INTEGER PRIMARY KEY {auto}, dog_id INTEGER NOT NULL,
        previous_handler_id INTEGER, primary_handler_id INTEGER, actor_user_id INTEGER,
        action VARCHAR(32) NOT NULL, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""")


def apply(c):
    last = c.scalar(text("""SELECT action FROM dog_ownership_events
        WHERE action IN ('initial','undo_initial') ORDER BY event_id DESC LIMIT 1"""))
    if last == "initial":
        return
    if c.scalar(text("SELECT COUNT(*) FROM dogs WHERE primary_handler_id IS NOT NULL")):
        raise RuntimeError("Unexpected pre-existing assignments")
    c.execute(text(f"""INSERT INTO dog_ownership_events (dog_id,primary_handler_id,action)
                        SELECT dog_id,sole,'initial' FROM ({GROUPS}) snapshot_rows"""))
    c.execute(text("""UPDATE dogs SET primary_handler_id=(
        SELECT e.primary_handler_id FROM dog_ownership_events e WHERE e.dog_id=dogs.dog_id
        AND e.action='initial' ORDER BY event_id DESC LIMIT 1)"""))
    if c.scalar(text("SELECT COUNT(primary_handler_id) FROM dogs")) != preview(c)[1]:
        raise RuntimeError("Assignment count mismatch")


def undo(c):
    # Only before reopening writes. Keep additive schema and audit intact.
    latest = c.scalar(text("SELECT action FROM dog_ownership_events ORDER BY event_id DESC LIMIT 1"))
    if latest == "undo_initial":
        return
    if latest != "initial" or c.scalar(text(
            "SELECT COUNT(*) FROM dog_ownership_events WHERE action NOT IN ('initial','undo_initial')")):
        raise RuntimeError("Manual review required after live changes")
    c.execute(text("""INSERT INTO dog_ownership_events (dog_id,previous_handler_id,action)
                      SELECT dog_id,primary_handler_id,'undo_initial' FROM dogs"""))
    c.execute(text("UPDATE dogs SET primary_handler_id=NULL"))


if __name__ == "__main__":
    engine = create_engine(os.environ["DATABASE_URL"], hide_parameters=True)
    with engine.connect() as conn:
        counts = preview(conn)
        print("total, sole, shared, unpaired:", counts)
        if len(sys.argv) > 1:
            if counts != tuple(map(int, sys.argv[2:])):
                raise SystemExit("Preview changed")
            if sys.argv[1] == "apply":
                schema(conn)
                conn.commit()
                apply(conn)
            elif sys.argv[1] == "undo":
                undo(conn)
            else:
                raise SystemExit("Unknown mode")
            conn.commit()
            print("assigned, pending:", tuple(conn.execute(text(
                "SELECT COUNT(primary_handler_id),COUNT(*)-COUNT(primary_handler_id) FROM dogs")).one()))
