"""Exercise real bearer dependencies against synthetic SQLite records only."""
import asyncio
import base64
import json
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import test_forum_email_integration as isolated
from fastapi import FastAPI
from app.routes import id_cards as cards, id_headshots as photos, public_api_routes
from app.models.role import Role
from app.models.dog import DogOwnershipEvent, DogStatusEvent
from app.routes import dog_routes, documents, admin_dogs, team_routes
from scripts import primary_owner as migration
from sqlalchemy import create_engine
from pathlib import Path
from tempfile import TemporaryDirectory
from app.models.handler_affiliations import HandlerAffiliation
from app.utils.id_card_access import private_id_responses
from app.utils.jwt_handler import create_access_token

database = isolated.database
HANDLER = "/api/id-cards/handlers/11"
TEAM = "/api/id-cards/teams/21"
OPTIONS = HANDLER + "/id-card-affiliations"
PERSON = "/api/id-headshots/handlers/11"
DOG = "/api/id-headshots/dogs/31"
PATHS = [HANDLER, TEAM, OPTIONS, PERSON, DOG]


class IdAccessTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET_KEY": "isolated-fixture-only"}))
        self.app = FastAPI()
        self.app.middleware("http")(private_id_responses)
        self.app.include_router(cards.router, prefix="/api")
        self.app.include_router(photos.router, prefix="/api")
        self.app.include_router(public_api_routes.router)
        self.tables = [model.__table__ for model in (
            DogStatusEvent, DogOwnershipEvent, cards.User, cards.Handler, cards.Team, cards.Dog, cards.Affiliation,
            HandlerAffiliation, cards.HandlerIdHeadshot, cards.DogIdHeadshot,
            cards.Certification, cards.Discipline, cards.Standard)]
        self.tables.extend(database.Base.metadata.tables[k] for k in ("roles", "user_roles"))
        database.Base.metadata.create_all(database.engine, tables=self.tables)
        self.db = database.SessionLocal()
        self.addCleanup(self.clean_database)
        for n in range(1, 4):
            self.db.add(cards.User(user_id=n, username=f"user{n}", first_name="A < B",
                                   last_name="Dummy", email=f"user{n}@example.invalid",
                                   password_hash="unused", is_active=n != 3))
            self.db.add(cards.Handler(handler_id=10+n, user_id=n, status="active"))
        member = self.db.get(cards.User, 1)
        member.roles.append(Role(role_id=1, role_name="member"))
        elevated = self.db.get(cards.User, 2)
        elevated.roles.extend([Role(role_id=2, role_name="supervisor"),
                                                 Role(role_id=3, role_name="admin")])
        self.db.add(cards.Team(team_id=21, dog_id=31, handler_id=11, status="active"))
        self.db.add(cards.Dog(primary_handler_id=11, dog_id=31, name="Test Dog"))
        now = datetime.utcnow()
        for n in range(1, 6):
            self.db.add(cards.Affiliation(affiliation_id=n, name=f"Brand{n}", is_active=n != 2))
            self.db.add(HandlerAffiliation(handler_id=12 if n == 3 else 11, affiliation_id=n,
                           started_at=now + timedelta(days=1 if n == 4 else -2),
                           ended_at=now if n == 5 else None))
        self.db.commit()
        self.owner = create_access_token(1)
        self.other = create_access_token(2, mfa_verified=True)

    def clean_database(self):
        self.db.close()
        database.Base.metadata.drop_all(database.engine, tables=self.tables)

    def request(self, path, expected, token=None, upload=False, method="GET", payload=None):
        url, _, query = path.partition("?")
        headers = [(b"authorization", b"Bearer " + token.encode())] if token else []
        body = b""
        if upload:
            headers.append((b"content-type", b"multipart/form-data; boundary=test"))
            body = (b'--test\r\nContent-Disposition: form-data; name="file"; filename="photo.png"\r\n'
                    b'Content-Type: image/png\r\n\r\n\x89PNG\r\n\x1a\nfixture\r\n--test--\r\n')

            if path.endswith("/documents/upload"):
                body = b'--test\r\nContent-Disposition: form-data; name="dog_id"\r\n\r\n31\r\n' + body
        if payload is not None:
            headers.append((b"content-type", b"application/json"))
            body = json.dumps(payload).encode()

        async def run():
            messages = []
            sent = False

            async def receive():
                nonlocal sent
                if sent:
                    await asyncio.Event().wait()
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(item):
                messages.append(item)

            await self.app({"type": "http", "http_version": "1.1", "scheme": "http",
                            "method": "POST" if upload else method, "path": url,
                            "query_string": query.encode(), "headers": headers}, receive, send)
            return messages

        start, *rest = asyncio.run(run())
        data = b"".join(m.get("body", b"") for m in rest)
        self.assertEqual(start["status"], expected, (path, data[:120]))
        if url.startswith("/api/id-"):
            self.assertIn(b"no-store", dict(start["headers"])[b"cache-control"])
        return data

    def test_auth_and_public_schema(self):
        routes = self.app.openapi()["paths"]
        for path in PATHS:
            for token in (None, "invalid", create_access_token(1, expires_minutes=-1),
                          create_access_token(3), create_access_token(1, extra={"typ": "2fa"})):
                self.request(path, 401, token)
            negative = path.replace("/11", "/-1").replace("/21", "/-1").replace("/31", "/-1")
            self.request(negative, 401)
            self.request(negative, 422, self.owner)
            self.request(path, 404, self.other)
        for name, methods in routes.items():
            for method in methods.values():
                self.assertEqual(bool(method.get("security")), name.startswith("/api/"))
        self.assertIn(b"Certificate not found", self.request("/verify/cert/-1", 404))

    def test_card_print_and_branding(self):
        choices = json.loads(self.request(OPTIONS, 200, self.owner))
        self.assertEqual([c["affiliation_id"] for c in choices], [None, 1])
        for path in (HANDLER, TEAM):
            self.assertIn(b"A &lt; B", self.request(path+"?layout=view", 200, self.owner))
            for n in range(1, 11):
                data = self.request(f"{path}?layout=sheet&slot={n}&affiliation_id=1", 200, self.owner)
                self.assertEqual(data.count(b'Brand1'), 1)
            self.assertEqual(self.request(path+"?layout=sheet&slot=all", 200, self.owner)
                             .count(b'class="placed-card"'), 10)
            for n in (2, 3, 4, 5, 888):
                self.request(f"{path}?affiliation_id={n}", 404, self.owner)
            for query in ("layout=wrong", "slot=0", "slot=11", "slot=bad", "affiliation_id=-1"):
                self.request(path+"?"+query, 422, self.owner)
        self.db.query(HandlerAffiliation).filter_by(affiliation_id=1).update({"ended_at": datetime.utcnow()})
        self.db.commit()
        self.request(HANDLER+"?affiliation_id=1", 404, self.owner)

    def test_photo_changes_and_shared_dog(self):
        for path in (PERSON, DOG):
            self.request(path, 404, self.owner)
            self.request(path, 200, self.owner, True)
            self.request(path, 200, self.owner, True)
            self.assertIn(b"fixture", self.request(path, 200, self.owner))
            self.request(path, 401, None, True)
            self.request(path, 401, create_access_token(1, extra={"typ":"2fa"}), True)
            self.request(path, 404, self.other, True)
        for model in (cards.HandlerIdHeadshot, cards.DogIdHeadshot):
            self.assertEqual(self.db.query(model).filter_by(is_active=True).count(), 1)
            self.assertEqual(self.db.query(model).count(), 2)
        self.assertIn(b"data:image/png;base64,iVBOR", self.request(TEAM, 200, self.owner))

    def test_shared_photo_read_only(self):
        self.request(DOG, 200, self.owner, True)
        photo = self.request(DOG, 200, self.owner)
        self.db.add(cards.Team(team_id=22, handler_id=12, dog_id=31, status="active"))
        self.db.get(cards.User, 3).is_active = True
        self.db.commit()
        other_team = "/api/id-cards/teams/22"
        unrelated = create_access_token(3)
        for path in (DOG, TEAM, other_team):
            self.request(path, 401)
            self.request(path, 404, unrelated)
        self.request(DOG, 404, unrelated, True)
        for actor, own, foreign in ((self.owner, TEAM, other_team),
                                    (create_access_token(2), other_team, TEAM)):
            self.assertEqual(photo, self.request(DOG, 200, actor))
            self.assertIn(b"data:image/png;base64," + base64.b64encode(photo),
                          self.request(own, 200, actor))
            self.request(foreign, 404, actor)
            self.request(DOG, 200 if actor == self.owner else 404, actor, True)
        self.db.query(cards.Team).filter_by(team_id=22).update({"status": "inactive"})
        self.db.commit()
        self.request(DOG, 404, self.other)
        self.request(DOG, 200, self.owner, True)
        self.assertEqual(photo, self.request(DOG, 200, self.owner))
        self.assertEqual(self.db.query(cards.DogIdHeadshot).count(), 3)


    def test_owner_and_admin(self):
        for module in (dog_routes, admin_dogs, documents, team_routes):
            self.app.include_router(module.router, prefix="/api")
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(documents, "UPLOAD_ROOT", Path(folder)))
        info = dict(name="Updated", breed="Fixture", sex="Male", dob=None, photo_url=None)
        def write(path, status, token, data, method="PUT"):
            return json.loads(self.request(path, status, token, method=method, payload=data))
        dog = "/api/dogs/31"
        admin = "/api/admin/dogs/31/owner"
        upload = "/api/documents/upload"
        change = dict(expected_handler_id=11, primary_handler_id=12)
        write("/api/teams/", 200, self.other, dict(dog_id=31, status="active"), "POST")
        self.assertTrue(json.loads(self.request(dog, 200, self.owner))["can_edit"])
        self.assertFalse(json.loads(self.request(dog, 200, self.other))["can_edit"])
        write(dog, 404, self.other, info)
        write(dog, 401, create_access_token(1, extra={"typ":"2fa"}), info)
        self.request(upload, 404, self.other, True)
        self.request(upload, 401, create_access_token(1, extra={"typ":"2fa"}), True)
        write("/api/dogs", 403, self.owner, {"user_id":2,"dog":info}, "POST")
        self.assertFalse(list(Path(folder).iterdir()))
        self.request(upload, 200, self.owner, True)
        self.assertTrue(write(dog, 200, self.owner, dict(info, primary_handler_id=12))["can_edit"])
        write(admin, 403, create_access_token(1, mfa_verified=True), change)
        write(admin, 403, create_access_token(2), change)
        self.request("/api/admin/dogs/ownership/options", 200, self.other)
        write(admin, 200, self.other, change)
        write(admin, 409, self.other, change)
        event = self.db.query(DogOwnershipEvent).one()
        self.assertEqual((event.previous_handler_id,event.primary_handler_id,event.actor_user_id),(11,12,2))
        write(dog, 404, self.owner, info)
        self.request(DOG, 404, self.owner, True)
        self.request(DOG, 200, create_access_token(2), True)
        self.request(DOG, 200, self.owner)
        write(admin, 200, self.other, dict(expected_handler_id=12, primary_handler_id=None))
        self.request(DOG, 404, self.other, True)
        self.request(upload, 404, self.owner, True)
        write(dog, 404, self.owner, info)
        write(admin, 200, self.other, dict(expected_handler_id=None, primary_handler_id=11))
        created = write("/api/dogs/", 200, self.owner, info, "POST")
        self.assertEqual(self.db.get(cards.Dog,created["dog_id"]).primary_handler_id,11)
        delegated = write("/api/dogs", 200, self.other, {"user_id": None, "dog":info}, "POST")
        self.assertIsNone(self.db.get(cards.Dog,delegated["dog_id"]).primary_handler_id)


    def test_dog_status(self):
        from datetime import date
        from app.routes import admin_teams
        for module in (dog_routes, admin_dogs, team_routes, admin_teams):
            self.app.include_router(module.router, prefix="/api")
        def write(url, code, token, status, method="PUT", **extra):
            return self.request(url, code, token, method=method, payload=dict(status=status, **extra))
        def state():
            self.db.expire_all()
            return [t.status for t in self.db.query(cards.Team).order_by(cards.Team.team_id)]
        dog, admin = "/api/dogs/31", "/api/admin/dogs/31"
        team, elevated = "/api/teams/21", "/api/admin/teams/21"
        self.db.add(cards.Team(team_id=22, dog_id=31, handler_id=12, status="retired"))
        self.db.add(cards.Team(team_id=23, dog_id=31, handler_id=11, status="suspended"))
        self.db.add(cards.Certification(certification_id=77, team_id=21, standard_id=1,
                    supervisor_id=1, date_awarded=date(2020,1,1), expires_at=date(2030,1,1), status="active"))
        self.db.commit()
        self.assertEqual(json.loads(self.request(dog,200,self.owner))["status"], "active")
        write(dog,401,None,"retired")
        write(dog,404,self.other,"retired")
        write(dog,422,self.owner,"unknown")
        write(dog,422,self.owner,None)
        write(admin,403,create_access_token(2),"deceased","PATCH")
        write(admin,403,create_access_token(1,mfa_verified=True),"retired","PATCH")
        write(team,401,None,"active")
        write(team,404,self.other,"active")
        self.assertEqual(state(),["active","retired","suspended"])
        write(dog,200,self.owner,"retired",expected_status="active")
        self.assertEqual(state(),["inactive"]*3)
        write(dog,409,self.owner,"active",expected_status="deceased")
        for target in ("active","suspended","retired"):
            write(team,409,self.owner,target)
            write(elevated,409,self.other,target,"PATCH")
        write("/api/teams/",409,self.other,"active","POST",dog_id=31)
        self.assertEqual(json.loads(self.request("/api/teams/mine",200,self.owner))["teams"],[])
        write(admin,200,self.other,"deceased","PATCH")
        write(team,409,self.owner,"active")
        self.assertEqual(state(),["inactive"]*3)
        write(admin,200,self.other,"active","PATCH")
        self.assertEqual(state(),["inactive"]*3)
        write(team,200,self.owner,"active")
        write(dog,200,self.owner,"deceased")
        self.assertEqual(state(),["inactive"]*3)
        self.assertEqual(self.db.get(cards.Certification,77).status,"active")
        self.assertIn(b"Standing: ACTIVE",self.request("/verify/cert/77",200))
        self.assertEqual(self.db.query(DogStatusEvent).count(),4)
        self.db.get(cards.Handler,11).status="inactive"
        self.db.commit()
        write(dog,404,self.owner,"active")
        self.db.get(cards.Handler,11).status="active"
        self.db.get(cards.Dog,31).primary_handler_id=None
        self.db.commit()
        write(dog,404,self.owner,"active")
        write(admin,200,self.other,"active","PATCH")

    def test_status_rollback_and_lock(self):
        from app.services.dog_status import lock_dog, update_dog_fields
        from app.schemas.dog_schema import DogUpdate
        from sqlalchemy.dialects.mysql import dialect
        from sqlalchemy import event
        locks = []
        def capture(execution):
            sql = str(execution.statement.compile(dialect=dialect()))
            if "FOR UPDATE" in sql:
                locks.append(sql)
        event.listen(self.db,"do_orm_execute",capture)
        dog = lock_dog(self.db,31)
        update_dog_fields(self.db,dog,DogUpdate(status="retired"),self.db.get(cards.User,1))
        self.db.flush()
        self.assertTrue(any("FROM dogs" in sql for sql in locks))
        self.db.rollback()
        self.assertEqual(self.db.get(cards.Team,21).status,"active")
        self.assertEqual(self.db.get(cards.Dog,31).status,"active")
        self.assertEqual(self.db.query(DogStatusEvent).count(),0)


class StatusMigrationTests(unittest.TestCase):
    def test_upgrade(self):
        from scripts.dog_status import upgrade, rollback_preflight
        with create_engine("sqlite://").begin() as c:
            for stmt in ("CREATE TABLE dogs(dog_id INT PRIMARY KEY)",
                         "CREATE TABLE teams(dog_id INT,status TEXT)",
                         "INSERT INTO dogs VALUES(1)",
                         "INSERT INTO teams VALUES(1,'inactive')"):
                c.exec_driver_sql(stmt)
            upgrade(c)
            rollback_preflight(c)
            c.exec_driver_sql("INSERT INTO dogs(dog_id) VALUES(2)")
            self.assertEqual(c.exec_driver_sql("SELECT status FROM dogs").scalars().all(),["active"]*2)
            c.exec_driver_sql("UPDATE dogs SET status='retired' WHERE dog_id=1")
            upgrade(c)
            with self.assertRaises(RuntimeError):
                rollback_preflight(c)
            self.assertEqual(c.exec_driver_sql("SELECT status FROM teams").scalar(),"inactive")


class MigrationTests(unittest.TestCase):
    def test_snapshot(self):
        with create_engine("sqlite://").begin() as c:
            for stmt in ("CREATE TABLE dogs(dog_id INT PRIMARY KEY)",
                         "CREATE TABLE handlers(handler_id INT PRIMARY KEY,user_id INT)",
                         "CREATE TABLE users(user_id INT PRIMARY KEY)",
                         "CREATE TABLE teams(handler_id INT,dog_id INT,status TEXT)",
                         "INSERT INTO dogs VALUES(1),(2),(3),(4)",
                         "INSERT INTO users VALUES(1),(2)",
                         "INSERT INTO handlers VALUES(11,1),(12,2)",
                         "INSERT INTO teams VALUES(11,1,'inactive'),(11,1,'active'),(12,2,'inactive'),"
                         "(11,2,'active'),(12,4,'inactive')"):
                c.exec_driver_sql(stmt)
            self.assertEqual(migration.preview(c),(4,2,1,1))
            for _ in range(2):
                migration.schema(c)
                migration.apply(c)
            self.assertEqual(c.exec_driver_sql("SELECT primary_handler_id FROM dogs ORDER BY dog_id").scalars().all(),
                             [11,None,None,12])
            self.assertEqual(c.exec_driver_sql("SELECT COUNT(*) FROM dog_ownership_events").scalar(),4)
            migration.undo(c)
            self.assertEqual(c.exec_driver_sql("SELECT COUNT(primary_handler_id) FROM dogs").scalar(),0)
            migration.apply(c)
            c.exec_driver_sql("INSERT INTO teams VALUES(11,3,'active')")
            migration.apply(c)
            self.assertIsNone(c.exec_driver_sql("SELECT primary_handler_id FROM dogs WHERE dog_id=3").scalar())
