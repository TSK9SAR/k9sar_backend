from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from app.database import get_db
from app.models.dog import Dog
from app.schemas.dog_schema import DogCreate, DogOut, DogUpdate
from app.utils.auth import require_admin, require_mfa_verified, get_token_payload
from app.utils.id_card_access import get_id_card_actor, require_primary, register_owner, can_edit_dog
from datetime import datetime
from app.utils.authz import require_member
from app.models.user import User
from app.models.handler import Handler
from app.models.dog import Dog
from app.models.team import Team
from app.services.dog_status import update_dog_fields


router = APIRouter(prefix="/dogs", tags=["Dogs"])



@router.get("/search")
def search_dogs(
    q: Optional[str] = Query(None),
    query: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
    current_user=Depends(get_id_card_actor),
):
    term = (q or query or "").strip()
    if not term:
        return []

    like = f"%{term}%"

    rows = (
        db.query(Dog)
        .filter((Dog.name.ilike(like)) | (Dog.breed.ilike(like)))
        .order_by(Dog.name.asc())
        .limit(limit)
        .all()
    )

    return [
        {
            "dog_id": d.dog_id,
            "name": d.name,
            "status": d.status,
            "breed": d.breed,
            "sex": d.sex,
            "dob": d.dob,
            "photo_url": getattr(d, "photo_url", None),
        }
        for d in rows
    ]

@router.post("/", response_model=DogOut)
def create_dog(dog: DogCreate,
               db: Session = Depends(get_db),
               current_user = Depends(get_id_card_actor)):
    require_member(current_user)
    handler = ensure_handler(db, current_user.user_id)
    new_dog = Dog(**dog.model_dump())
    db.add(new_dog)
    db.flush()
    register_owner(db, new_dog, handler.handler_id, current_user, "registration")
    db.commit()
    db.refresh(new_dog)
    new_dog.can_edit = can_edit_dog(db, current_user, new_dog)
    return new_dog

@router.get("/owned/list")
def owned_dogs(db: Session = Depends(get_db), actor: User = Depends(get_id_card_actor)):
    rows = db.query(Dog.dog_id, Dog.name).join(Handler, Handler.handler_id == Dog.primary_handler_id).filter(
        Handler.user_id == actor.user_id).order_by(Dog.name)
    return [{"dog_id": key, "name": name} for key, name in rows]


@router.get("/{dog_id}", response_model=DogOut)
def get_dog(dog_id: int, db: Session = Depends(get_db), current_user = Depends(get_id_card_actor)):
    dog = db.query(Dog).filter(Dog.dog_id == dog_id).first()
    if not dog:
        raise HTTPException(status_code=404, detail="Dog not found")
    dog.can_edit = can_edit_dog(db, current_user, dog)
    return dog

@router.put("/{dog_id}", response_model=DogOut)
def update_dog(dog_id: int, update: DogUpdate,
               db: Session = Depends(get_db),
               current_user = Depends(get_id_card_actor)):
    dog = require_primary(db, current_user, dog_id)
    update_dog_fields(db, dog, update, current_user)
    db.commit()
    db.refresh(dog)
    dog.can_edit = True
    return dog


def ensure_handler(db: Session, user_id: int) -> Handler:
    handler = db.query(Handler).filter(Handler.user_id == user_id).first()
    if handler:
        return handler
    handler = Handler(user_id=user_id, status="active")
    db.add(handler)
    db.flush()
    return handler

@router.post("")
def add_dog(payload: dict, db: Session = Depends(get_db), current_user: User = Depends(get_id_card_actor), claims=Depends(get_token_payload)):
    # payload:
    # { "dog": { "name": "...", ... } }
    # { "user_id": 123, "dog": {...} }  # elevated acting for someone else

    target_user_id = payload.get("user_id", current_user.user_id)
    if target_user_id is not None and (type(target_user_id) is not int or target_user_id <= 0):
        raise HTTPException(422, "Invalid target account")
    delegated = target_user_id != current_user.user_id
    if delegated:
        require_admin(db, current_user)
        require_mfa_verified(claims)
        if target_user_id is not None and not db.get(User, target_user_id):
            raise HTTPException(422, "Unknown account")

    dog_data = payload.get("dog") or {}
    if not dog_data.get("name"):
        raise HTTPException(status_code=422, detail="dog.name is required")

    try:
        handler = ensure_handler(db, target_user_id) if target_user_id is not None else None

        dog = Dog(
            name=dog_data["name"],
            breed=dog_data.get("breed"),
            sex=dog_data.get("sex"),
            dob=dog_data.get("dob"),
            photo_url=dog_data.get("photo_url"),
        )
        db.add(dog)
        db.flush()

        register_owner(db, dog, handler.handler_id if handler else None, current_user,
                       "admin_registration" if delegated else "registration")
        if handler is None:
            db.commit()
            return {"dog_id": dog.dog_id, "team_id": None, "handler_id": None}
        # create the pairing team row (this is the “team” in your schema)
        team = Team(handler_id=handler.handler_id, dog_id=dog.dog_id, status="active")
        db.add(team)
        db.flush()

        db.commit()
        return {
            "dog_id": dog.dog_id,
            "team_id": team.team_id,
            "handler_id": handler.handler_id,
        }
    except Exception:
        db.rollback()
        raise
