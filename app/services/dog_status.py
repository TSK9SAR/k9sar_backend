"""Serialize team writes and dog changes on the same InnoDB dog row."""
from fastapi import HTTPException
from app.models.dog import Dog, DogStatusEvent
from app.models.team import Team
from app.models.handler import Handler


def lock_dog(db, dog_id):
    dog = db.query(Dog).filter_by(dog_id=dog_id).populate_existing().with_for_update().first()
    if dog is None:
        raise HTTPException(404, "Dog not found")
    return dog


def check_team_status(dog, status):
    if dog.status != "active" and status != "inactive":
        raise HTTPException(409, f"This dog is {dog.status}. Its teams must stay inactive.")


def locked_team(db, team_id, actor=None):
    # Locate first, then lock dog before team, matching dog status changes.
    q = db.query(Team.dog_id).filter(Team.team_id == team_id)
    if actor is not None:
        q = q.join(Handler, Handler.handler_id == Team.handler_id).filter(Handler.user_id == actor.user_id)
    dog_id = q.scalar()
    if dog_id is None:
        raise HTTPException(404, "Team not found")
    dog = lock_dog(db, dog_id)
    team = db.query(Team).filter_by(team_id=team_id, dog_id=dog_id).populate_existing().with_for_update().first()
    if team is None or (actor is not None and team.handler.user_id != actor.user_id):
        raise HTTPException(404, "Team not found")
    return team, dog


def update_dog_fields(db, dog, payload, actor):
    # Caller holds the dog row lock until commit, including any team updates.
    fields = payload.model_dump(exclude_unset=True)
    expected = fields.pop("expected_status", None)
    if "status" in fields:
        new = fields.pop("status")
        if new is None:
            raise HTTPException(422, "Dog status cannot be empty")
        if expected is not None and expected != dog.status:
            raise HTTPException(409, "Dog status changed. Reload before saving.")
        if new != dog.status:
            count = 0
            if new != "active":
                count = db.query(Team).filter(Team.dog_id == dog.dog_id,
                    Team.status.is_distinct_from("inactive")).update(
                        {Team.status: "inactive"}, synchronize_session=False)
            db.add(DogStatusEvent(dog_id=dog.dog_id, previous_status=dog.status,
                                  status=new, actor_user_id=actor.user_id, teams_changed=count))
            dog.status = new
    for key, value in fields.items():
        setattr(dog, key, value)
