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
            cards.User, cards.Handler, cards.Team, cards.Dog, cards.Affiliation,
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
            self.db.add(cards.Handler(handler_id=10+n, user_id=n))
        elevated = self.db.get(cards.User, 2)
        elevated.roles.extend([Role(role_id=2, role_name="supervisor"),
                                                 Role(role_id=3, role_name="admin")])
        self.db.add(cards.Team(team_id=21, dog_id=31, handler_id=11, status="active"))
        self.db.add(cards.Dog(dog_id=31, name="Test Dog"))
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

    def request(self, path, expected, token=None, upload=False):
        url, _, query = path.partition("?")
        headers = [(b"authorization", b"Bearer " + token.encode())] if token else []
        body = b""
        if upload:
            headers.append((b"content-type", b"multipart/form-data; boundary=test"))
            body = (b'--test\r\nContent-Disposition: form-data; name="file"; filename="photo.png"\r\n'
                    b'Content-Type: image/png\r\n\r\n\x89PNG\r\n\x1a\nfixture\r\n--test--\r\n')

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
                            "method": "POST" if upload else "GET", "path": url,
                            "query_string": query.encode(), "headers": headers}, receive, send)
            return messages

        start, *rest = asyncio.run(run())
        data = b"".join(m.get("body", b"") for m in rest)
        self.assertEqual(start["status"], expected, (path, data[:120]))
        if url.startswith("/api/"):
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
            self.request(DOG, 404, actor, True)
        self.db.query(cards.Team).filter_by(team_id=22).update({"status": "inactive"})
        self.db.commit()
        self.request(DOG, 404, self.other)
        self.request(DOG, 404, self.owner, True)
        self.assertEqual(photo, self.request(DOG, 200, self.owner))
        self.assertEqual(self.db.query(cards.DogIdHeadshot).count(), 1)
