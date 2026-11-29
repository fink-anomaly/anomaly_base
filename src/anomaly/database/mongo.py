import json
from typing import Any, List, Optional

from beanie import init_beanie, PydanticObjectId
from models.mongo import reaction, User, ImageDocument
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from database.reaction_errors import AmbiguousReaction

async def initialize_database(Settings):
   client = AsyncIOMotorClient(Settings.DATABASE_URL)
   await init_beanie(database=client.db_name,
                     document_models=[reaction, User, ImageDocument])

class Database:
    def __init__(self, model):
        self.model = model

    async def save(self, document, *, publication=None) -> None:
        if publication is None:
            await document.create()
        else:
            with publication(document.id):
                await document.create()

    async def get(self, id: str) -> Any:
        doc = await self.model.get(id)
        if doc:
            return doc
        return False

    async def get_all(self) -> List[Any]:
        docs = await self.model.find_all().to_list()
        return docs

    async def update(self, id: PydanticObjectId, body: BaseModel) -> Any:
        doc_id = id
        des_body = body.dict()

        des_body = {k: v for k, v in des_body.items() if v is not None}
        update_query = {"$set": {
            field: value for field, value in des_body.items()
        }}

        doc = await self.get(doc_id)
        if not doc:
            return False
        await doc.update(update_query)
        return doc

    async def delete(self, id: PydanticObjectId) -> bool:
        doc = await self.get(id)
        if not doc:
            return False
        await doc.delete()
        return True

    async def update_owned(self, id: PydanticObjectId, user: str, changes: dict):
        doc = await self.model.get_motor_collection().find_one_and_update(
            {"_id": id, "user": user}, {"$set": changes},
            return_document=ReturnDocument.AFTER,
        )
        return self.model.model_validate(doc) if doc else False

    async def delete_owned(self, id: PydanticObjectId, user: str, *, cleanup=None) -> bool:
        collection = self.model.get_motor_collection()
        condition = {"_id": id, "user": user}
        if cleanup is not None:
            if await collection.find_one(condition, {"_id": 1}) is None:
                return False
            # ObjectIds are allocated once per upload. A repeated cleanup for
            # the same ID cannot affect a newly uploaded notification.
            cleanup()
        result = await collection.delete_one(condition)
        return result.deleted_count > 0
    
    async def delete_all_with_user(self, user: str) -> bool:
        result = await self.model.get_motor_collection().delete_many({"user": user})
        return result.deleted_count > 0

    async def find_with_user(self, name: str) -> List:
        if name == 'admin':
            return self.model.find_all()
        return await self.find_by_owner(name)

    async def find_by_owner(self, name: str):
        return self.model.find_many({"user": name})

    async def record_label(self, user, ztf_id, candid_id, tag, changed_at):
        """Return the previous tag, or None for a newly created reaction."""
        collection = self.model.get_motor_collection()
        identity = {'user': user, 'candid_id': candid_id}
        if not candid_id:
            identity.update(ztf_id=ztf_id, candid_id={'$in': [None, '']})
        key = json.dumps([user, 'candid', candid_id] if candid_id else [user, 'object', ztf_id])
        changes = {'tag': tag, 'changed_at': changed_at}
        while True:
            rows = await collection.find(identity, {'tag': 1}).limit(2).to_list(2)
            if len(rows) > 1:
                raise AmbiguousReaction()
            if rows:
                row = rows[0]
                if row['tag'] == tag:
                    return tag
                updated = await collection.update_one({**identity, **row}, {'$set': changes})
                if updated.matched_count:
                    return row['tag']
                continue  # The label was changed or deleted after our lookup.
            try:
                await collection.insert_one({
                    'user': user, 'ztf_id': ztf_id, 'candid_id': candid_id, 'label_key': key, **changes,
                })
                return None
            except DuplicateKeyError:
                # Retry only collisions on this identity. An unrelated unique
                # index in an existing installation must not cause a retry loop.
                if not await collection.find_one({**identity, 'label_key': key}, {'_id': 1}):
                    raise

    async def find_with_ztfid(self, ztf_id: str, user: str) -> Any:
        search_result = self.model.find_one({'ztf_id': ztf_id, 'user': user})
        if await search_result.count():
            return search_result
        return False

    async def find_with_candid(self, candid_id: str, user: str) -> Any:
        return await self.model.find_one({'candid_id': candid_id, 'user': user})

    async def find_with_tgid(self, tg_id: str) -> Any:
        search_result = self.model.find_one({'tg_id': tg_id})
        if await search_result.count():
            return search_result
        return None
    
    async def delete_all_with_ztf_id(self, ztf_id: str) -> bool:
        search_result = self.model.find({"ztf_id": ztf_id})
        if not (await search_result.count() > 0):
            return False
        await search_result.delete()
        return True
