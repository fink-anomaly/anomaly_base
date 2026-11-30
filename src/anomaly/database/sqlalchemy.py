from typing import ClassVar
from sqlalchemy import JSON, engine, or_
from database.reaction_errors import AmbiguousReaction
from sqlalchemy.exc import IntegrityError
from sqlmodel import Field, Session, SQLModel, select, insert, update, delete

from loguru import logger

def Database(cls):
    return cls

class Base(SQLModel, table=False):
    engine: ClassVar[engine] = None
    class rows(list):
        async def to_list(self):
            return self

    @classmethod
    async def get_all(cls):
        with Session(cls.engine) as sess:
            return [o for o, in sess.execute(select(cls)) ]

    @classmethod
    async def find_one(cls, expr):
        with Session(cls.engine) as sess:
            return sess.execute(select(cls).where(expr)).scalar()

    @classmethod
    async def save(cls, inst, *, publication=None):
        with Session(cls.engine, expire_on_commit=publication is None) as sess:
            sess.add(inst)
            if publication is None:
                sess.commit()
                sess.refresh(inst)
            else:
                sess.flush()  # Allocate the ID without exposing the new row.
                with publication(inst.id):
                    sess.commit()

    async def set(self, changes):
        with Session(self.engine) as sess:
            sess.query(self.__class__).filter(self.__class__.id==self.id).update(changes)
            sess.commit()

    @classmethod
    async def find_with_user(cls, name):
        with Session(cls.engine) as sess:
            return cls.rows( [ i for (i,) in sess.execute(select(cls).where(cls.user == name)).all() ] )

    find_by_owner = find_with_user

    @classmethod
    async def find_with_ztfid(cls, ztfid, user):
        with Session(cls.engine) as sess:
            return sess.execute(select(cls).where(cls.ztf_id == ztfid).where(cls.user == user)).scalar()

    @classmethod
    async def find_with_candid(cls, candid, user):
        with Session(cls.engine) as sess:
            return sess.execute(select(cls).where(cls.candid_id == candid).where(cls.user == user)).scalar()

    @classmethod
    async def get(cls, oid):
        return await cls.find_one(cls.id == oid)

    @classmethod
    async def delete(cls, oid):
        o = await cls.get(oid)

        if not o:
            return False

        with Session(cls.engine) as sess:
            sess.execute(delete(cls).where(cls.id == oid))
            sess.commit()
        return True

    @classmethod
    async def update_owned(cls, oid, user, changes):
        with Session(cls.engine) as sess:
            result = sess.execute(update(cls).where(cls.id == oid, cls.user == user).values(**changes))
            sess.commit()
            if not result.rowcount:
                return False
            return sess.execute(select(cls).where(cls.id == oid, cls.user == user)).scalar_one()

    @classmethod
    async def delete_owned(cls, oid, user, *, cleanup=None):
        with Session(cls.engine) as sess:
            result = sess.execute(delete(cls).where(cls.id == oid, cls.user == user))
            if not result.rowcount:
                return False
            # Before commit, the deletion still holds the database write lock.
            # If cleanup raises, Session rolls back and the row can be retried.
            if cleanup is not None:
                cleanup()
            sess.commit()
            return True

    @classmethod
    async def delete_all_with_user(cls, user):
        with Session(cls.engine) as sess:
            result = sess.execute(delete(cls).where(cls.user == user))
            sess.commit()
            return result.rowcount > 0

        
class User(Base, table=True):
    __tablename__ = "users"
    id: int | None  = Field (default=None, primary_key=True)
    name: str
    password: str
    tg_id: str | None = None


class AccountNotificationData(Base, table=False):
    username: str = Field(primary_key=True)
    preferences: dict = Field(sa_type=JSON, nullable=False)

    @classmethod
    def load(cls, username):
        with Session(cls.engine) as session:
            record = session.get(cls, username)
            return record.preferences if record else {}

    @classmethod
    def store(cls, username, preferences):
        update_existing = update(cls).where(cls.username == username).values(preferences=preferences)
        with Session(cls.engine) as session:
            if not session.execute(update_existing).rowcount:
                session.add(cls(username=username, preferences=preferences))
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                # Another request can create the settings row after the update.
                if not session.execute(update_existing).rowcount:
                    raise
                session.commit()


class NotificationSettingsRecord(AccountNotificationData, table=True):
    __tablename__ = 'notification_settings'


class NotificationDisplayRecord(AccountNotificationData, table=True):
    __tablename__ = 'notification_display'


class FilterValidationRecord(AccountNotificationData, table=True):
    __tablename__ = 'notification_filter_validation'


class ImageDocument(Base, table=True):
    __tablename__ = "images"
    id: int | None  = Field (default=None, primary_key=True)
    description: str
    ztf_id: str
    user: str
    candid_id: str | None = Field(default=None, index=True)

class TokenResponse(Base, table=True):
    __tablename__ = "tokens"
    id: int | None  = Field (default=None, primary_key=True)
    access_token: str
    token_type: str

class reaction(Base, table=True):
    __tablename__ = "reactions"

    id: int | None  = Field (default=None, primary_key=True)
    ztf_id: str
    tag: str
    user: str | None
    changed_at: str | None
    candid_id: str | None = Field(default=None, index=True)

    @classmethod
    async def record_label(cls, user, ztf_id, candid_id, tag, changed_at):
        with Session(cls.engine) as session, session.begin():
            # Serialize web and Telegram writers for this owner, including on SQLite
            # where SELECT FOR UPDATE does not acquire a write lock.
            locked = session.execute(update(User).where(User.name == user).values(name=User.name))
            if not locked.rowcount:
                raise ValueError("Reaction owner does not exist")
            query = select(cls).where(cls.user == user)
            if candid_id:
                query = query.where(cls.candid_id == candid_id)
            else:
                query = query.where(cls.ztf_id == ztf_id, or_(cls.candid_id.is_(None), cls.candid_id == ''))
            rows = session.scalars(query.limit(2)).all()
            if len(rows) > 1:
                raise AmbiguousReaction()
            if rows:
                previous = rows[0].tag
                if previous != tag:
                    rows[0].tag = tag
                    rows[0].changed_at = changed_at
                return previous
            session.add(cls(user=user, ztf_id=ztf_id, candid_id=candid_id, tag=tag, changed_at=changed_at))
            return None

update_reaction = reaction
