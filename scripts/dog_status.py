"""Additive migration. No application imports, credential output or team updates."""
import os
import sys
from sqlalchemy import create_engine, inspect, text


def upgrade(c):
    mysql = c.dialect.name == "mysql"
    if "status" not in {col["name"] for col in inspect(c).get_columns("dogs")}:
        kind = ("ENUM('active','retired','deceased')" if mysql else
                "TEXT CHECK(status IN ('active','retired','deceased'))")
        c.exec_driver_sql(f"ALTER TABLE dogs ADD COLUMN status {kind} NOT NULL DEFAULT 'active'")
    auto = "AUTO_INCREMENT" if mysql else ""
    c.exec_driver_sql(f"""CREATE TABLE IF NOT EXISTS dog_status_events (
        event_id INTEGER PRIMARY KEY {auto}, dog_id INTEGER NOT NULL,
        actor_user_id INTEGER NOT NULL, previous_status VARCHAR(12) NOT NULL,
        status VARCHAR(12) NOT NULL, teams_changed INTEGER NOT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    if mysql:
        column = next(col for col in inspect(c).get_columns("dogs") if col["name"] == "status")
        if (getattr(column["type"], "enums", None) != ["active", "retired", "deceased"]
                or column["nullable"] or str(column["default"]).strip("'") != "active"):
            raise RuntimeError("Unexpected dog status column")
    check(c)


def check(c):
    if c.scalar(text("""SELECT COUNT(*) FROM dogs d JOIN teams t ON t.dog_id=d.dog_id
                        WHERE d.status<>'active' AND (t.status IS NULL OR t.status<>'inactive')""")):
        raise RuntimeError("Conflicting dog and team status")


def rollback_preflight(c):
    # Never drop a live status or audit entry. Roll code back with team writes locked.
    check(c)
    if c.scalar(text("SELECT COUNT(*) FROM dog_status_events")) or c.scalar(
            text("SELECT COUNT(*) FROM dogs WHERE status<>'active'")):
        raise RuntimeError("Status changes exist. Keep the schema and use a forward fix.")


if __name__ == "__main__":
    with create_engine(os.environ["DATABASE_URL"], hide_parameters=True).begin() as conn:
        {"upgrade": upgrade, "rollback-preflight": rollback_preflight}[sys.argv[1]](conn)
        print("Dogs, active defaults, events:", tuple(conn.execute(text(
            "SELECT COUNT(*), COUNT(CASE WHEN status='active' THEN 1 END), "
            "(SELECT COUNT(*) FROM dog_status_events) FROM dogs")).one()))
