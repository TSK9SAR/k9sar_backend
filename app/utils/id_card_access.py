"""Member-only ID resources. Printing and self-service photos need no step-up."""
from datetime import datetime

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from app.models.handler import Affiliation, Handler
from app.models.handler_affiliations import HandlerAffiliation
from app.models.team import Team
from app.models.dog import Dog, DogOwnershipEvent
from app.models.user import User
from app.utils.auth import get_current_user, get_token_payload


def require_access_token(payload: dict = Depends(get_token_payload)):
    if payload.get("typ") != "access" or not isinstance(payload.get("exp"), (int, float)):
        raise HTTPException(401, "Invalid access token", headers={"WWW-Authenticate": "Bearer"})


def get_id_card_actor(
    _token=Depends(require_access_token),
    actor: User = Depends(get_current_user),
) -> User:
    return actor


def unavailable():
    return HTTPException(404, "ID resource unavailable")


def owned_handler(db: Session, actor: User, handler_id: int):
    handler = db.query(Handler).filter_by(handler_id=handler_id, user_id=actor.user_id).first()
    if handler is None:
        raise unavailable()
    return handler


def owned_team(db: Session, actor: User, team_id: int):
    row = (db.query(Team, Handler)
           .join(Handler, Handler.handler_id == Team.handler_id)
           .filter(Team.team_id == team_id, Handler.user_id == actor.user_id).first())
    if row is None:
        raise unavailable()
    return row


def is_primary(db: Session, actor: User, dog: Dog) -> bool:
    return dog.primary_handler_id is not None and db.query(Handler.handler_id).filter_by(
        handler_id=dog.primary_handler_id, user_id=actor.user_id).first() is not None


def can_edit_dog(db: Session, actor: User, dog: Dog) -> bool:
    return is_primary(db, actor, dog) and db.query(Handler.handler_id).filter(
        Handler.handler_id == dog.primary_handler_id, Handler.status == "active").first() is not None


def require_primary(db: Session, actor: User, dog_id: int) -> Dog:
    dog = db.query(Dog).filter_by(dog_id=dog_id).populate_existing().with_for_update().first()
    if not dog or not can_edit_dog(db, actor, dog):
        raise unavailable()
    return dog


def register_owner(db: Session, dog: Dog, handler_id: int | None, actor: User, action: str):
    db.add(DogOwnershipEvent(dog_id=dog.dog_id, previous_handler_id=dog.primary_handler_id,
                             primary_handler_id=handler_id, actor_user_id=actor.user_id, action=action))
    dog.primary_handler_id = handler_id


def can_read_dog_photo(db: Session, actor: User, dog_id: int) -> bool:
    dog = db.get(Dog, dog_id)
    if dog and is_primary(db, actor, dog):
        return True
    return (db.query(Team.team_id)
            .join(Handler, Handler.handler_id == Team.handler_id)
            .filter(Team.dog_id == dog_id, Team.status == "active",
                    Handler.user_id == actor.user_id).first() is not None)


def eligible_affiliations(db: Session, handler_id: int):
    return db.query(Affiliation).filter(
        Affiliation.is_active.is_(True),
        Affiliation.affiliation_id.in_(
            db.query(HandlerAffiliation.affiliation_id).filter(
                HandlerAffiliation.handler_id == handler_id,
                HandlerAffiliation.started_at <= datetime.utcnow(),
                HandlerAffiliation.ended_at.is_(None),
            )
        ),
    )


def card_branding(db: Session, handler_id: int, affiliation_id: int | None):
    if affiliation_id is None:
        return None
    row = eligible_affiliations(db, handler_id).filter_by(affiliation_id=affiliation_id).first()
    if row is None:
        raise unavailable()
    return row


async def private_id_responses(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/api/id-cards/", "/api/id-headshots/", "/api/dogs/", "/api/admin/dogs/")):
        response.headers["Cache-Control"] = "private, no-store, no-transform"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            )
    return response
