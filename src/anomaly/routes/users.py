from fastapi import APIRouter, HTTPException, status, Depends, Form, Response
from fastapi.security import OAuth2PasswordRequestForm
from starlette.concurrency import run_in_threadpool
from auth.jwt_handler import create_access_token
from TNS.submit import tns_transfer
from TNS.client import LightCurveRetrievalError, TNSSettings, TNSConfigurationError, TNSUpstreamError, report_reply
from database import Database
from auth.hash_password import HashPassword
from auth.authenticate import authenticate, oauth2_scheme, verify_access_token
import configparser
from hashlib import sha256
import os
import aiohttp

from models.base_types import User, TokenResponse
from notification_settings import (
    DEFAULT_DISPLAY_DAYS, NotificationDisplaySettings,
    SPARK_FILTER_ERRORS, SPARK_FILTER_POLICY, FilterValidation, NotificationSettings,
    SparkNotificationFilter, SparkValidationUnavailable, check_spark_filter,
)
from database.settings import Settings

MODEL_SERVICE_IP = os.getenv('MODEL_SERVICE_IP')
USE_MONGO = Settings().is_mongo()

if not USE_MONGO:
    from database.sqlalchemy import FilterValidationRecord, NotificationDisplayRecord, NotificationSettingsRecord

user_router = APIRouter(
    tags=["User"],
)


users = Database(User)
hash_password = HashPassword()

config = configparser.ConfigParser()
config.read(["secret_data.ini", "/run/anomaly-config.ini"])
if not config.has_option('NOTIF', 'master_pass'):
    config['NOTIF'] = { 'master_pass':os.environ['TG_TOKEN'] }

@user_router.post("/signup")
async def sign_user_up(user: User) -> dict:
    user_exist = await User.find_one(User.name == user.name)
    if user_exist:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with name provided exists already."
        )

    hashed_password = hash_password.create_hash(user.password)
    user.password = hashed_password
    await users.save(user)
    return {
        "message": "User created successfully"
    }


async def read_notification_preferences(username: str) -> dict:
    if USE_MONGO:
        account = await User.get_motor_collection().find_one({'name': username}, {'notification_settings': 1})
        if account is None:
            raise HTTPException(status_code=404, detail='Account not found.')
        return account.get('notification_settings', {})

    return await run_in_threadpool(NotificationSettingsRecord.load, username)


async def notification_display_days(username: str) -> int:
    if USE_MONGO:
        account = await User.get_motor_collection().find_one({'name': username}, {'notification_display': 1})
        display = (account or {}).get('notification_display', {})
    else:
        display = await run_in_threadpool(NotificationDisplayRecord.load, username)
    return display.get('days', DEFAULT_DISPLAY_DAYS)


@user_router.put('/notification-settings/display', status_code=status.HTTP_204_NO_CONTENT)
async def store_notification_display(display: NotificationDisplaySettings, username: str = Depends(authenticate)):
    if USE_MONGO:
        result = await User.get_motor_collection().update_one(
            {'name': username}, {'$set': {'notification_display': display.model_dump()}},
        )
        if not result.matched_count:
            raise HTTPException(status_code=404, detail='Account not found.')
    else:
        await run_in_threadpool(NotificationDisplayRecord.store, username, display.model_dump())


def expression_hash(expression: str) -> str:
    return sha256(expression.encode()).hexdigest()


def has_server_validation(preferences: dict, expression: str) -> bool:
    return preferences.get('_spark_validation') == {
        'policy': SPARK_FILTER_POLICY, 'expression_hash': expression_hash(expression),
    }


@user_router.get('/notification-settings', response_model=NotificationSettings)
async def load_notification_settings(response: Response, token: str = Depends(oauth2_scheme)):
    claims = verify_access_token(token)
    preferences = await read_notification_preferences(claims['user'])
    selection = preferences.get('filter')
    expression = (selection or {}).get('expression')
    if claims.get('notification_validator') is True and expression:
        if has_server_validation(preferences, expression):
            response.headers['X-Fink-Filter-Validated'] = '1'
        else:
            selection = None
    return {'notification_count': preferences.get('notification_count'), 'filter': selection}


@user_router.put('/notification-settings', response_model=NotificationSettings)
async def store_notification_settings(preferences: NotificationSettings, username: str = Depends(authenticate)):
    data = preferences.model_dump()
    if isinstance(preferences.filter, SparkNotificationFilter):
        expression = preferences.filter.expression
        stored = await read_notification_preferences(username)
        if not has_server_validation(stored, expression):
            try:
                result = await run_in_threadpool(check_spark_filter, expression, username)
            except SparkValidationUnavailable as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if result != 'valid':
                raise HTTPException(status_code=422, detail=SPARK_FILTER_ERRORS[result])
        data['_spark_validation'] = {'policy': SPARK_FILTER_POLICY, 'expression_hash': expression_hash(expression)}

    if USE_MONGO:
        result = await User.get_motor_collection().update_one({'name': username}, {'$set': {'notification_settings': data}})
        if not result.matched_count:
            raise HTTPException(status_code=404, detail='Account not found.')
    else:
        await run_in_threadpool(NotificationSettingsRecord.store, username, data)
    return preferences


@user_router.get('/notification-settings/validation')
async def load_filter_validation(username: str = Depends(authenticate)):
    if USE_MONGO:
        account = await User.get_motor_collection().find_one(
            {'name': username}, {'notification_settings': 1, 'notification_filter_validation': 1},
        ) or {}
        preferences = account.get('notification_settings', {})
        validation = account.get('notification_filter_validation', {})
    else:
        preferences = await run_in_threadpool(NotificationSettingsRecord.load, username)
        validation = await run_in_threadpool(FilterValidationRecord.load, username)

    expression = (preferences.get('filter') or {}).get('expression')
    if not expression:
        return {'result': None}
    if not has_server_validation(preferences, expression):
        return {'result': 'needs_validation'}
    if validation.get('expression_hash') == expression_hash(expression):
        return validation
    return {'result': 'valid'}


@user_router.put('/notification-settings/validation', status_code=status.HTTP_204_NO_CONTENT)
async def store_filter_validation(validation: FilterValidation, token: str = Depends(oauth2_scheme)):
    claims = verify_access_token(token)
    if claims.get('notification_validator') is not True:
        raise HTTPException(status_code=403, detail='Only the Fink job can report Spark validation.')

    username = claims['user']
    data = validation.model_dump()
    if USE_MONGO:
        await User.get_motor_collection().update_one({'name': username}, {'$set': {'notification_filter_validation': data}})
    else:
        await run_in_threadpool(FilterValidationRecord.store, username, data)


def tns_call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except TNSConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LightCurveRetrievalError as exc:
        raise HTTPException(status_code=502, detail=str(exc), headers={"X-TNS-Submission": "not-sent"}) from exc
    except TNSUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def authorized_tns_settings(user: str = Depends(authenticate)):
    settings = tns_call(TNSSettings.load)
    if user not in settings.allowed_users:
        raise HTTPException(status_code=403, detail="This account is not authorized to submit or inspect TNS reports.")
    return settings


@user_router.post("/submitTNS", status_code=202)
def submit_form(
    object_id: str = Form(...),
    remarks: str = Form(...),
    reporter: str = Form(...),
    at_type: str = Form(...),
    environment: str = Form(...),
    settings: TNSSettings = Depends(authorized_tns_settings)
) -> dict:
    if environment != settings.environment:
        raise HTTPException(status_code=409, detail="The TNS environment changed. Reload the page before submitting.")
    # A regular def runs blocking requests in FastAPI's thread pool.
    return tns_call(tns_transfer,
        objectId=object_id,
        remarks=remarks,
        reporter=reporter,
        attype=at_type,
        settings=settings,
    )


@user_router.get("/tns/reports/{report_id}")
def get_tns_report(report_id: int, environment: str | None = None, settings: TNSSettings = Depends(authorized_tns_settings)) -> dict:
    if report_id <= 0:
        raise HTTPException(status_code=422, detail="Report ID must be positive.")
    if environment is None:
        raise HTTPException(status_code=409, detail="Reload the page and check the receipt in its original TNS environment.")
    if environment != settings.environment:
        raise HTTPException(status_code=409, detail="The TNS environment changed. Check this receipt in its original environment.")
    return tns_call(report_reply, settings, report_id)


@user_router.get("/tns/config")
def get_tns_config(settings: TNSSettings = Depends(authorized_tns_settings)) -> dict:
    return {"environment": settings.environment}

@user_router.get("/{postfix}")
async def get_tgid_by_postfix(postfix):
    user_exist = await User.find_one(User.name == postfix)
    if not user_exist:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    return user_exist.tg_id

@user_router.get("/get_postfix/{tg_id}")
async def get_postfix_by_tgid(tg_id: str):
    user_exist = await User.find_one(User.tg_id == str(tg_id))
    if not user_exist:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    return user_exist.name

@user_router.get("/get_tgid/{username}")
async def get_tgid_by_postfix(username: str):

    user_exist = await User.find_one(User.name == username)

    if not user_exist:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    return user_exist.tg_id

@user_router.post("/signin", response_model=TokenResponse)
async def sign_user_in(user: OAuth2PasswordRequestForm = Depends()) -> dict:
    user_exist = await User.find_one(User.name == user.username)
    if not user_exist:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User with name does not exist."
        )

    is_fink_job = user.password == config['NOTIF']['master_pass']
    if is_fink_job or hash_password.verify_hash(user.password, user_exist.password):
        access_token = create_access_token(user_exist.name, notification_validator=is_fink_job)
        return {
            "access_token": access_token,
            "token_type": "Bearer"
        }

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid details passed."
    )

@user_router.post("/logout")
def logout(response: Response):
    response.delete_cookie(key="access_token", path="/")
    return {"message": "Выход выполнен успешно"}

@user_router.post("/connect")
async def connect_with_tg(user: User) -> dict:
    user_exist = await User.find_one(User.name == user.name)
    if not user_exist:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User with name not found."
        )

    if not hash_password.verify_hash(user.password, user_exist.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid details passed."
        )

    await user_exist.set({User.tg_id: user.tg_id})
    return {
        "message": "User connected successfully"
    }

async def authenticate_user(username: str, plain_password: str) -> User:
    user = await User.find_one(User.name == username)
    if not user:
        return False

    if not hash_password.verify_hash(plain_password, user.hashed_password):
        return False

    return user

async def fetch_last_update(model_name: str):
    url = f"http://{MODEL_SERVICE_IP}/get_last_update_model?model_name={model_name}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            if response.status == 200:
                data = await response.json()
                if data.get("last_update_time") is not None:
                    data["last_update_time"] = data["last_update_time"] + f' ({data.get("num_reactions")} reactions)'
                return data
            else:
                return f"Error: {response.status} - {await response.text()}"

async def fetch_last_download(model_name: str):
    url = f"http://{MODEL_SERVICE_IP}/get_last_download_model?model_name={model_name}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            if response.status == 200:
                data = await response.json()
                return data
            else:
                return f"Error: {response.status} - {await response.text()}"

async def fetch_training_status(model_name: str):
    url = f"http://{MODEL_SERVICE_IP}/get_training_status?model_name={model_name}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            if response.status == 200:
                data = await response.json()
                return data
            else:
                return {"training_status": 0}

@user_router.get("/get_last_update_model/{model_name}")
async def get_last_update_model(model_name: str):
    result = await fetch_last_update(model_name)
    return result

@user_router.get("/get_last_download_model/{model_name}")
async def get_last_download_model(model_name: str):
    result = await fetch_last_download(model_name)
    return result

@user_router.get("/get_training_status/{model_name}")
async def get_training_status(model_name: str):
    result = await fetch_training_status(model_name)
    return result
