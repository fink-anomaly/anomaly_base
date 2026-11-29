import os
import asyncio
import sys
import requests
import telebot
import uvicorn
import datetime

from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Response, status, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from typing import Dict, List, Optional
from pydantic import BaseModel

from loguru import logger

from database.settings import Settings

from models.base_types import reaction
from models.base_types import User

from routes.users import users as users_base
from routes.reactions import reactions
from routes.reactions import reactions_router
from routes.upload import image_router, notification_image_paths
from routes.upload import images
from routes.users import config
from routes.users import get_postfix_by_tgid
from routes.users import user_router

from auth.hash_password import HashPassword
from auth.jwt_handler import create_access_token
from auth.jwt_handler import get_current_user_from_cookie, get_current_user_from_token
from auth.authenticate import authenticate_cookie, oauth2_scheme_cookie
from auth.webhook import validate_webhook_secret, verify_telegram_webhook
from rendering import notification_is_visible, render_description
from telegram_status import (
    CHECKING, CONFIGURATION_ERROR, bot_api_call, monitor_webhook, telegram_proxy_url, telegram_session,
)
from web_push import WebPush

SERVICE_VERSION = 0.11

class Update(BaseModel):
    update_id: int
    message: dict


logger.remove()
logger.add(sys.stdout, enqueue=True)

@asynccontextmanager
async def init_db(app: FastAPI):
    await settings.initialize_database()
    app.state.web_push = await asyncio.to_thread(WebPush.load)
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

    push_task = asyncio.create_task(app.state.web_push.run()) if app.state.web_push else None
    try:
        yield
    finally:
        tasks = [task for task in (monitor, push_task) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


bot = telebot.TeleBot(config['NOTIF']['master_pass'])

app = FastAPI(lifespan=init_db)
app.mount("/static", StaticFiles(directory="static"), name="static")
app.include_router(user_router,  prefix="/user")
app.include_router(reactions_router, prefix="/reaction")
app.include_router(image_router, prefix='/images')

templates = Jinja2Templates(directory="templates")
settings = Settings()
hash_password = HashPassword()


@app.get('/notification-worker.js', include_in_schema=False)
def notification_worker():
    return FileResponse(
        Path(__file__).with_name('notification-worker.js'), media_type='application/javascript',
        headers={'Cache-Control': 'no-cache'},
    )


@app.get('/manifest.webmanifest', include_in_schema=False)
def web_app_manifest():
    return JSONResponse({
        'id': '/', 'name': 'Anomaly Base', 'short_name': 'Anomaly Base',
        'start_url': '/', 'scope': '/', 'display': 'standalone',
        'theme_color': '#f4d8ce', 'background_color': '#ffffff',
    }, media_type='application/manifest+json')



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


async def handle_callback_query(callback_query: CallbackQuery):
    callback_data = callback_query.data
    is_anomaly = False if 'NA' in callback_data else True

    try:
        _, candid_id, ztf_id = callback_data.split('_')
    except ValueError:
        logger.error(f"Invalid callback_data format received: {callback_data}. Expected 'TYPE_CANDID_ZTFID'.")
        return

    username = await get_postfix_by_tgid(
        callback_query.from_user['id']
    )

    data = {
        'ztf_id': ztf_id,
        'candid_id': candid_id,
        'tag': 'ANOMALY' if is_anomaly else 'NOT ANOMALY',
        'user': username,
        'changed_at': str(datetime.datetime.now())
    }

    new_reaction = reaction.parse_obj(data)

    event = await reactions.find_with_candid(new_reaction.candid_id, username)

    answer_text = (
        f"Tag '{new_reaction.tag}' has been set for object {ztf_id} (candid: {candid_id})."
    )

    is_changed = not event or event.tag != new_reaction.tag
    if not event:
        await reactions.save(new_reaction)
    elif is_changed:
        await event.set({'tag': new_reaction.tag, 'changed_at': new_reaction.changed_at})
    else:
        answer_text = f"Status '{event.tag}' is already set for {ztf_id}. No changes are required."

    api_url = f"https://api.telegram.org/bot{config['NOTIF']['master_pass']}"

    inline_keyboard = {
        "inline_keyboard": [
            [
                {"text": "Anomaly" if not is_anomaly else 'SET', "callback_data": f"A_{candid_id}_{ztf_id}"},
                {"text": "Not anomaly" if is_anomaly else 'SET', "callback_data": f"NA_{candid_id}_{ztf_id}"}
            ]
        ]
    }

    async with telegram_session(app.state.telegram_proxy) as session:
        answer = await bot_api_call(session, api_url, 'answerCallbackQuery', data={
            'callback_query_id': callback_query.id, 'text': answer_text,
        })
        if answer is None:
            logger.warning('Telegram callback could not be acknowledged.')

        if is_changed:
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
        events = await reactions.find_with_user(username)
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


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    user = None
    data = []
    tiles = []
    im_ids = []
    try:
        user = await authenticate_cookie(await oauth2_scheme_cookie(request))
        user = string_extra(user)

        if user:
            try:
                data = await get_reactions_table(user.name)
            except Exception:
                logger.exception('Could not load reaction history')
            tiles = await (await images.find_with_user(user.name)).to_list()
        now_utc = datetime.datetime.utcnow()
        for obj in tiles:
            if not notification_is_visible(obj.description, now_utc):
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
        "tiles": im_ids,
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
    r = requests.post(f'https://{config["SERVER"]["domen"]}:443/user/connect', json={
        'name': users[tg_id]['name'],
        'password': password,
        'tg_id': str(tg_id)
    })
    if r.status_code != 200:
        send_bot_message(tg_id, f'The server returned the error {r.status_code}. Error text: {r.text}')
    else:
        send_bot_message(tg_id, f'Login {users[tg_id]["name"]} has been successfully linked to tg_id {tg_id}')



if __name__ == '__main__':
    keypath = "certs/privkey.pem"
    certpath = "certs/fullchainl.pem"
    if os.path.isfile(keypath) and os.path.isfile(certpath):
        uvicorn.run("main:app", host="0.0.0.0", port=443, reload=True,
            ssl_keyfile=keypath,
            ssl_certfile=certpath)
    else:
        uvicorn.run("main:app", host="0.0.0.0", port=8080, reload=False)
