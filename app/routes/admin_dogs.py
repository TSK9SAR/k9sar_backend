from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import Optional
from pydantic import BaseModel
from datetime import date, datetime
from app.database import get_db
from app.utils.auth import require_supervisor, require_mfa_verified, require_admin
from app.utils.id_card_access import register_owner
from app.models.handler import Handler
from app.models.user import User
from app.models.team import Team
from app.models.dog import Dog
from app.schemas.dog_schema import DogStatus
from app.services.dog_status import lock_dog, update_dog_fields

router = APIRouter(prefix="/admin/dogs", tags=["admin-dogs"])

class AdminDogOut(BaseModel):
    status: DogStatus
    dog_id: int
    name: Optional[str] = None
    breed: Optional[str] = None
    sex: Optional[str] = None
    dob: Optional[date] = None
    photo_url: Optional[str] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True  # pydantic v2

class AdminDogPatch(BaseModel):
    status: DogStatus | None = None
    expected_status: DogStatus | None = None
    name: Optional[str] = None
    breed: Optional[str] = None
    sex: Optional[str] = None
    dob: Optional[date] = None
    photo_url: Optional[str] = None

@router.get("/{dog_id}", response_model=AdminDogOut)
def admin_get_dog(
    dog_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_supervisor),
):
    d = db.query(Dog).filter(Dog.dog_id == dog_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Dog not found")
    return d

@router.patch("/{dog_id}", response_model=AdminDogOut)
def admin_patch_dog(
    dog_id: int,
    payload: AdminDogPatch,
    db: Session = Depends(get_db),
    current_user=Depends(require_supervisor),
    _mfa=Depends(require_mfa_verified),  # <-- add this
):
    d = lock_dog(db, dog_id)
    update_dog_fields(db, d, payload, current_user)
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


class OwnerChange(BaseModel):
    expected_handler_id: int | None
    primary_handler_id: int | None


@router.get("/ownership/options")
def ownership_options(db: Session = Depends(get_db), actor=Depends(require_admin),
                      _mfa=Depends(require_mfa_verified)):
    dogs = db.query(Dog).order_by(Dog.name).all()
    handlers = db.query(Handler.handler_id, User.first_name, User.last_name).join(
        User, User.user_id == Handler.user_id).order_by(User.last_name, User.first_name)
    pairs = {}
    for dog_id, handler_id, status in db.query(Team.dog_id, Team.handler_id, Team.status):
        linked = pairs.setdefault(dog_id, {})
        linked[handler_id] = linked.get(handler_id, False) or status == "active"
    return {"dogs": [{"id": d.dog_id, "name": d.name, "owner": d.primary_handler_id,
                      "pairs": pairs.get(d.dog_id, {})} for d in dogs],
            "handlers": [{"id": key, "name": f"{first or ''} {last or ''}".strip()}
                         for key, first, last in handlers]}


@router.put("/{dog_id}/owner")
def change_owner(dog_id: int, payload: OwnerChange, db: Session = Depends(get_db),
                 actor=Depends(require_admin), _mfa=Depends(require_mfa_verified)):
    dog = db.query(Dog).filter_by(dog_id=dog_id).with_for_update().first()
    if dog is None:
        raise HTTPException(404, "Dog not found")
    if dog.primary_handler_id != payload.expected_handler_id:
        raise HTTPException(409, "Owner changed. Reload before confirming.")
    target = payload.primary_handler_id
    if target is not None and not db.get(Handler, target):
        raise HTTPException(422, "Unknown handler")
    if target != dog.primary_handler_id:
        register_owner(db, dog, target, actor, "admin_change")
        db.commit()
    return {"primary_handler_id": target}
