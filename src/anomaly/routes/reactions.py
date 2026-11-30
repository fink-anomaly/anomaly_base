from typing import List
import datetime
from database import Database
from database.reaction_errors import AmbiguousReaction
from fastapi import APIRouter, HTTPException, status, Depends
from models.base_types import reaction, ObjectId
from pydantic import BaseModel, ConfigDict
from auth.authenticate import authenticate
import aiohttp
import os
import json

reactions_router = APIRouter(
    tags=["Reactions"]
)

reactions = Database(reaction)

MODEL_SERVICE_IP = os.getenv('MODEL_SERVICE_IP')


class ReactionPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    tag: str

@reactions_router.get("/", response_model=List[reaction])
async def retrieve_all_reactions() -> List[reaction]:
    events = await reactions.get_all()
    return events

async def fetch_retrain_model(model_name: str, positive: list, negative: list):
    url = f"http://{MODEL_SERVICE_IP}/retrain_model"
    payload = {
        "model_name": model_name,
        "positive": positive,
        "negative": negative
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(url, json=payload) as response:
            if response.status == 200:
                data = await response.json()
                return data.get("status")
            else:
                return f"Error: {response.status} - {await response.text()}"

@reactions_router.get("/retrain_model{model_name}")
async def retrain_model(model_name: str, user: str = Depends(authenticate)):
    return {
        'message': 'Your model is scheduled to be trained via cron. The new training is launched once a day.'
    }
    events = await reactions.find_with_user(model_name)
    events = await events.to_list()
    events = [dict(obj) for obj in events]
    positive = [obj['ztf_id'] for obj in events if obj['tag'] == 'ANOMALY']
    negative = [obj['ztf_id'] for obj in events if obj['tag'] == 'NOT ANOMALY']
    return await fetch_retrain_model(model_name, positive, negative)

@reactions_router.post("/new")
async def create_reaction(new_reaction: reaction, user: str = Depends(authenticate)) -> dict:
    try:
        previous = await reactions.record_label(user, new_reaction.ztf_id, new_reaction.candid_id or None,
                                                new_reaction.tag, str(datetime.datetime.now()))
    except AmbiguousReaction as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"message": "Updated!" if previous is not None else "Reaction added successfully",
            "created": previous is None}



@reactions_router.delete("/{num}")
async def delete_reaction(num: ObjectId, user: str = Depends(authenticate)) -> dict:
    event = await reactions.delete_owned(num, user)
    if event:
        return {
            "message": "Reaction deleted successfully"
        }
    raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reaction with supplied ID does not exist"
    )


@reactions_router.delete("/delete_user/{name}")
async def delete_reaction_from_user(name: str, user: str = Depends(authenticate)) -> dict:
    """
    
    """
    if name != user:
        raise HTTPException(status_code=404, detail="Reactions not found")
    event = await reactions.delete_all_with_user(user)
    if event:
        return {
            "message": "Reactions deleted successfully"
        }
    raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reaction with supplied names does not exist"
    )


@reactions_router.put("/{num}", response_model=reaction)
async def update_reaction(num: ObjectId, new_data: ReactionPatch, user: str = Depends(authenticate)) -> reaction:
    event = await reactions.update_owned(num, user, {
        'tag': new_data.tag,
        'changed_at': str(datetime.datetime.now()),
    })
    if event:
        return event
    raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reaction with supplied ID does not exist"
    )
