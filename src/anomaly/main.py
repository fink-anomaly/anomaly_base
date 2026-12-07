import os
import asyncio
from hmac import compare_digest
from pathlib import Path
import sys
import requests
import telebot
import uvicorn
import datetime
import re

from contextlib import asynccontextmanager, suppress

from bson.errors import InvalidId
from fastapi import Depends, FastAPI, HTTPException, Response, status, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from typing import Dict, List, Optional
from pydantic import BaseModel

from loguru import logger

from database.settings import Settings
from database.reaction_errors import AmbiguousReaction

from models.base_types import ObjectId, User

from routes.users import users as users_base
from routes.reactions import reactions
from routes.reactions import reactions_router
from routes.upload import image_router, notification_image_paths, telegram_feedback_key
from routes.upload import images
from routes.users import config
from routes.users import user_router
from routes.users import read_notification_display
from notification_settings import DEFAULT_DISPLAY_DAYS, NotificationDisplaySettings

from auth.hash_password import HashPassword
from auth.jwt_handler import create_access_token
from auth.jwt_handler import get_current_user_from_cookie, get_current_user_from_token
from auth.authenticate import authenticate_cookie, oauth2_scheme_cookie
from auth.webhook import validate_webhook_secret, verify_telegram_webhook
from rendering import render_description
from telegram_status import (
    CHECKING, CONFIGURATION_ERROR, bot_api_call, monitor_webhook, telegram_proxy_url, telegram_session,
)

SERVICE_VERSION = 0.11

class Update(BaseModel):
    update_id: int
    message: dict


logger.remove()
logger.add(sys.stdout, enqueue=True)

@asynccontextmanager
async def init_db(app: FastAPI):
    await settings.initialize_database()
    app.state.telegram_warning = None
    app.state.telegram_proxy = None
    app.state.telegram_proxy_invalid = False
    telebot.apihelper.proxy = None
    try:
        proxy = telegram_proxy_url(config.get('SERVER', 'bot_proxy', raw=True, fallback=''))
    except ValueError:
        app.state.telegram_proxy_invalid = True
        app.state.telegram_warning = CONFIGURATION_ERROR
        logger.warning(CONFIGURATION_ERROR)
    else:
        app.state.telegram_proxy = proxy
        if proxy:
            telebot.apihelper.proxy = {'https': proxy}

    monitor = None
    if not app.state.telegram_proxy_invalid and config.get('SERVER', 'init_bot', fallback='false').lower() == 'true':
        domain = config.get('SERVER', 'domen', fallback='').strip()
        try:
            secret = validate_webhook_secret(settings.TELEGRAM_WEBHOOK_SECRET)
        except ValueError:
            secret = None
        if domain and secret:
            app.state.telegram_warning = CHECKING
            monitor = asyncio.create_task(monitor_webhook(
                app.state, config['NOTIF']['master_pass'], f'https://{domain}/telegram-webhook', secret,
                proxy_url=app.state.telegram_proxy,
            ))
        else:
            app.state.telegram_warning = CONFIGURATION_ERROR
            logger.warning(CONFIGURATION_ERROR)

    try:
        yield
    finally:
        if monitor is not None:
            monitor.cancel()
            with suppress(asyncio.CancelledError):
                await monitor


bot = telebot.TeleBot(config['NOTIF']['master_pass'])

app = FastAPI(lifespan=init_db)
# Compose mounts persistent image storage at /app/static. Serve release JavaScript
# first so old files in that mount cannot shadow the scripts shipped with the API.
app.mount("/static/assets/js", StaticFiles(directory=Path(__file__).with_name("web_js")), name="web_js")
app.mount("/static", StaticFiles(directory="static", packages=[("web_assets", "public")]), name="static")
app.include_router(user_router,  prefix="/user")
app.include_router(reactions_router, prefix="/reaction")
app.include_router(image_router, prefix='/images')

templates = Jinja2Templates(directory="templates")
settings = Settings()
hash_password = HashPassword()



class CallbackQuery(BaseModel):
    id: str
    from_user: dict
    message: dict
    data: str


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    verify_telegram_webhook(request, settings.TELEGRAM_WEBHOOK_SECRET)
    if request.app.state.telegram_proxy_invalid:
        raise HTTPException(status_code=503, detail="Telegram connection is unavailable")
    update = await request.json()
    if "callback_query" in update:
        data = {
            'id': update["callback_query"]['id'],
            'from_user': update["callback_query"]['from'],
            'message': update["callback_query"]['message'],
            'data': update["callback_query"]['data']
        }
        callback_query = CallbackQuery(**data)
        await handle_callback_query(callback_query)
    else:
        if request.headers.get("content-type") == "application/json":
            json_str = await request.json()
            update = telebot.types.Update.de_json(json_str)
            bot.process_new_updates([update])
        else:
            raise HTTPException(status_code=400, detail="Invalid request")
    return {"status": "ok"}


def telegram_notifications_row():
    domain = config.get('SERVER', 'domen', fallback='').strip()
    if not domain:
        return []
    return [{"text": "Open Notifications", "url": f"https://{domain}/#notifications"}]


async def save_telegram_feedback(callback_query: CallbackQuery):
    if re.fullmatch(r'(?:A|NA)_[^_]+_[^_]+', callback_query.data):
        # Old messages name the alert but have no information about its account.
        row = telegram_notifications_row()
        keyboard = {"inline_keyboard": [row]} if row else None
        return 'Choose the account and mark the object in Anomaly Base.', keyboard

    unavailable = ('This button is no longer available. Mark the object in Anomaly Base.', None)
    match = re.fullmatch(r'v2:(A|NA):([0-9a-f]{24}|[1-9][0-9]{0,18}):([0-9a-f]{24})', callback_query.data)
    if not match:
        return unavailable

    action, identifier, key = match.groups()
    try:
        card_id = ObjectId(identifier)
    except (InvalidId, ValueError):
        return unavailable
    if isinstance(card_id, int) and not 0 < card_id < 2**63:
        return unavailable

    card = await images.get(card_id)
    if not card or not compare_digest(key, telegram_feedback_key(card)):
        return unavailable

    owner = await User.find_one(User.name == card.user)
    sender = callback_query.from_user.get('id')
    if not owner or type(sender) is not int or owner.tg_id != str(sender):
        return 'This notification is linked to a different Telegram account.', None

    tag = 'ANOMALY' if action == 'A' else 'NOT ANOMALY'
    try:
        previous = await reactions.record_label(owner.name, card.ztf_id, card.candid_id or None, tag,
                                                str(datetime.datetime.now()))
    except AmbiguousReaction as exc:
        return str(exc), None
    if previous == tag:
        return f"{owner.name}: {card.ztf_id} is already marked {tag}.", None

    inline_keyboard = {
        "inline_keyboard": [
            [
                {"text": 'SET' if action == 'A' else 'Anomaly', "callback_data": f"v2:A:{card.id}:{key}"},
                {"text": 'SET' if action == 'NA' else 'Not anomaly', "callback_data": f"v2:NA:{card.id}:{key}"},
            ]
        ]
    }
    if row := telegram_notifications_row():
        inline_keyboard['inline_keyboard'].append(row)
    return f'{owner.name}: {card.ztf_id} marked {tag}.', inline_keyboard


async def handle_callback_query(callback_query: CallbackQuery):
    answer_text, inline_keyboard = await save_telegram_feedback(callback_query)
    api_url = f"https://api.telegram.org/bot{config['NOTIF']['master_pass']}"

    async with telegram_session(app.state.telegram_proxy) as session:
        answer = await bot_api_call(session, api_url, 'answerCallbackQuery', data={
            'callback_query_id': callback_query.id, 'text': answer_text[:200],
        })
        if answer is None:
            logger.warning('Telegram callback could not be acknowledged.')

        if inline_keyboard is not None:
            edit = await bot_api_call(session, api_url, 'editMessageReplyMarkup', json={
                'chat_id': callback_query.message['chat']['id'],
                'message_id': callback_query.message['message_id'],
                'reply_markup': inline_keyboard,
            })
            if edit is None:
                logger.warning('Telegram callback buttons could not be updated.')



async def get_reactions_table(name) -> list[dict]:
    records = await (await reactions.find_with_user(name)).to_list()
    dated, undated = [], []
    for record in records:
        row = dict(record)
        try:
            timestamp = datetime.datetime.fromisoformat(row.get('changed_at'))
            if timestamp.tzinfo is not None:
                timestamp = timestamp.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError):
            row['changed_at'] = None
            undated.append(row)
        else:
            row['changed_at'] = timestamp.strftime('%Y-%m-%d %H:%M:%S')
            dated.append((timestamp, row))

    dated.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in dated] + undated

@app.get("/all_reactions")
async def all_reactions():
    return RedirectResponse(url="/reaction/")


@app.post("token")
async def login_for_access_token(
        response: Response,
        form_data: OAuth2PasswordRequestForm = Depends()
) -> Dict[str, str]:
    user = await User.find_one(User.name == form_data.username)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect username or password")
    if hash_password.verify_hash(form_data.password, user.password):
        access_token = create_access_token(user.name)
        response.set_cookie(
            key="access_token",
            value=f"Bearer {access_token}",
            httponly=True
        )
        return {"access_token": access_token, "token_type": "bearer"}
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect username or password")

@app.get("/all_users_reactions")
async def all_users_reactions():
    all_users = await users_base.get_all()
    users_info = []
    for obj in all_users:
        username = obj.name
        events = await reactions.find_by_owner(username)
        events = await events.to_list()
        events = [dict(obj) for obj in events]

        positive = [
            {'ztf_id': ev['ztf_id'], 'candid_id': ev['candid_id']}
            for ev in events if ev['tag'] == 'ANOMALY'
        ]
        negative = [
            {'ztf_id': ev['ztf_id'], 'candid_id': ev['candid_id']}
            for ev in events if ev['tag'] == 'NOT ANOMALY'
        ]

        reaction_list = [obj['tag'] for obj in events]
        users_info.append(
            {
                "model_name": username,
                "positive": positive,
                "negative": negative,
                "reactions": reaction_list
            }
        )
    return users_info

@app.get("/auth/login", response_class=HTMLResponse)
async def login_get(request: Request):
    context = {
        "request": request,
    }
    return templates.TemplateResponse("index.html", context)


class LoginForm:
    def __init__(self, request: Request):
        self.request: Request = request
        self.errors: List = []
        self.username: Optional[str] = None
        self.password: Optional[str] = None

    async def load_data(self):
        form = await self.request.form()
        self.username = form.get("username")
        self.password = form.get("password")

    async def is_valid(self):
        if not self.username:
            self.errors.append("Login is required")
        if not self.password:
            self.errors.append("A valid password is required")
        if not self.errors:
            return True
        return False

@app.get("/version")
def get_version():
    return {"version": SERVICE_VERSION}

@app.post("/auth/login", response_class=HTMLResponse)
async def login_post(request: Request):
    form = LoginForm(request)
    await form.load_data()
    if await form.is_valid():
        try:
            response = RedirectResponse("/", status.HTTP_302_FOUND)
            await login_for_access_token(response=response, form_data=form)
            form.__dict__.update(msg="Login Successful!")
            print("[green]Login successful!!!!")
            return response
        except HTTPException:
            form.__dict__.update(msg="")
            form.__dict__.get("errors").append("Incorrect Login or Password")
            return templates.TemplateResponse("index.html", form.__dict__)
    return templates.TemplateResponse("index.html", form.__dict__)


class attr_carrier:
    def __init__(self):
        pass


class string_extra(str):
    def __init__(self, string):
        self.string = string
        self.name = self.string

    def __str__(self):
        return self.string


def extract_utc_timestamp(text):
    for line in text.splitlines():
        if line.startswith("UTC:"):
            utc_str = line[4:].strip()
            break
    else:
        raise ValueError("UTC Time not in description!")
    dt = datetime.strptime(utc_str, "%Y-%m-%d %H:%M:%S.%f")
    timestamp_seconds = dt.timestamp()

    return timestamp_seconds


def get_datetime_from_description(description: str) -> datetime.datetime | None:
    """
    Parses a description string, extracts the UTC timestamp,
    and converts it to a datetime object.
    """
    if not description:
        return None

    match = re.search(r"UTC.*?([\d]{4}-[\d]{2}-[\d]{2}\s[\d:.]+)", description)
    if not match:
        return None

    utc_str = match.group(1).strip()

    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(utc_str, fmt)
        except ValueError:
            continue

    return None


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    user = None
    display = NotificationDisplaySettings(days=DEFAULT_DISPLAY_DAYS)
    data = []
    account_reaction_count = None
    tiles = []
    im_ids = []
    try:
        user = await authenticate_cookie(await oauth2_scheme_cookie(request))
        user = string_extra(user)

        if user:
            display = await read_notification_display(user.name)
            try:
                data = await get_reactions_table(user.name)
                account_reaction_count = sum(row['user'] == user.name for row in data)
            except Exception:
                logger.exception('Could not load reaction history')
            tiles = await (await images.find_with_user(user.name)).to_list()
        now_utc = datetime.datetime.utcnow()
        display_window = datetime.timedelta(days=display.days)

        for obj in tiles:
            tile_date = get_datetime_from_description(obj.description)
            if not tile_date or now_utc - tile_date > display_window:
                continue

            buf = attr_carrier()
            curve, cutout = notification_image_paths(obj.id)
            buf.curve = curve.as_posix()
            buf.cutout = cutout.as_posix()
            buf.description = render_description(obj.description)
            buf.ztf_id = obj.ztf_id
            buf.id = obj.id
            if hasattr(obj, 'candid_id'):
                buf.candid_id = obj.candid_id
            else:
                buf.candid_id = obj.candid_id

            im_ids.append(buf)


        im_ids = im_ids[::-1]

    except HTTPException:
        pass

    except Exception as e:
        import traceback
        logger.info('Serving / failed: %s' % traceback.format_exc())

    context = {
        "user": user,
        "request": request,
        "table": data,
        "token": request.cookies.get('access_token') if not user is None else '',
        "count": len(data) if not data is None else 0,
        "account_reaction_count": account_reaction_count,
        "tiles": im_ids,
        "display_days": display.days,
        "display_columns": display.columns,
        "max_display_days": datetime.timedelta.max.days,
        'tiles_count': len(im_ids)
    }
    return templates.TemplateResponse("index.html", context)

@app.get("/ReadME.html", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("ReadME.html", {"request": request})

users = {}


def send_bot_message(chat_id, text):
    try:
        bot.send_message(chat_id, text, timeout=10)
    except (requests.RequestException, telebot.apihelper.ApiException):
        logger.warning('Telegram bot could not send a message.')
        return False
    return True


@bot.message_handler(commands=['help'])
def help(message):
    help_message = """The following commands are available:
/start bot start
/connect link the login in the database to the telegram account
"""
    send_bot_message(message.from_user.id, help_message)


@bot.message_handler(commands=['start'])
def start(message):
    send_bot_message(message.from_user.id, "Hello! Use /connect to connect the bot to your account in the database")


@bot.message_handler(commands=['connect'])
def model(message):
    if send_bot_message(message.from_user.id, "Enter your username in the database"):
        users[message.from_user.id] = {}
        bot.register_next_step_handler(message, save_login)

def save_login(message):
    user, tg_id = message.text, message.from_user.id
    if send_bot_message(tg_id, "Enter the password"):
        users[tg_id]['name'] = user
        bot.register_next_step_handler(message, save_password)

def save_password(message):
    password, tg_id = message.text, message.from_user.id
    username = users[tg_id]['name']
    domain = config.get('SERVER', 'domen', fallback='').strip()
    if not domain:
        send_bot_message(tg_id, 'Account linking is unavailable. Contact the service administrator.')
        return
    try:
        response = requests.post(
            f'https://{domain}:443/user/connect',
            json={'name': username, 'password': password, 'tg_id': str(tg_id)},
            timeout=(5, 10), allow_redirects=False,
        )
    except requests.RequestException:
        send_bot_message(tg_id, 'Could not confirm the account link. Try /connect again later.')
        return
    if response.status_code == 200:
        send_bot_message(tg_id, f'Login {username} has been successfully linked to tg_id {tg_id}')
    elif response.status_code in (401, 404):
        send_bot_message(tg_id, 'Check your username and password, then try /connect again.')
    else:
        send_bot_message(tg_id, 'Could not confirm the account link. Try /connect again later.')



def tls_files(*directories):
    for directory in directories:
        key = directory / 'privkey.pem'
        for filename in ('fullchain.pem', 'fullchainl.pem'):
            chain = directory / filename
            if key.is_file() and chain.is_file():
                return {'ssl_keyfile': str(key), 'ssl_certfile': str(chain)}
    return {}


if __name__ == '__main__':
    tls = tls_files(Path('/certs'), Path('certs'))
    uvicorn.run(app, host="0.0.0.0", port=443 if tls else 8080, **tls)
