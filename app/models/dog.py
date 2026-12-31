from sqlalchemy import Enum, ForeignKey, Column, Integer, String, DateTime
from sqlalchemy.sql import func
from sqlalchemy.orm import relationship
from app.database import Base

class Dog(Base):
    __tablename__ = "dogs"

    dog_id = Column(Integer, primary_key=True, index=True)
    primary_handler_id = Column(Integer, ForeignKey("handlers.handler_id", ondelete="RESTRICT"), nullable=True, index=True)
    status = Column(Enum("active", "retired", "deceased", name="dog_status", create_constraint=True),
                    nullable=False, default="active", server_default="active")
    name = Column(String(100), nullable=False)
    breed = Column(String(100))
    sex = Column(String(20))
    dob = Column(DateTime)
    photo_url = Column(String(255))
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # documents = relationship("Document", back_populates="dog")

    teams = relationship(
        "Team",
        back_populates="dog",
        cascade="all, delete-orphan",
    )


class DogOwnershipEvent(Base):
    """Immutable snapshots survive deletion of the referenced records."""
    __tablename__ = "dog_ownership_events"
    event_id = Column(Integer, primary_key=True)
    dog_id = Column(Integer, nullable=False, index=True)
    previous_handler_id = Column(Integer)
    primary_handler_id = Column(Integer)
    actor_user_id = Column(Integer)
    action = Column(String(32), nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())


class DogStatusEvent(Base):
    __tablename__ = "dog_status_events"
    event_id = Column(Integer, primary_key=True)
    dog_id = Column(Integer, nullable=False, index=True)
    actor_user_id = Column(Integer, nullable=False)
    previous_status = Column(String(12), nullable=False)
    status = Column(String(12), nullable=False)
    teams_changed = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
