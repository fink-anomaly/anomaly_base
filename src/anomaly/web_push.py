"""Persistent Web Push subscriptions and background delivery for the cabinet."""

import asyncio
import base64
import binascii
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator
from py_vapid import Vapid
from pywebpush import WebPushException, webpush
import requests

DELIVERY_TTL = 24 * 60 * 60
RETRY_DELAYS = (30, 120, 600)


def decode_base64url(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise ValueError('Expected base64url data.')
    try:
        return base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
    except binascii.Error as exc:
        raise ValueError('Invalid base64url data.') from exc


def validate_endpoint(value):
    if not re.fullmatch(r'https://[-A-Za-z0-9._~%:/?&=+@!$()*;,]+', value):
        raise ValueError('Expected an HTTPS Web Push endpoint.')
    url = urlsplit(value)
    host = url.hostname
    if not host or url.netloc not in (host, f'{host}:443') or not url.path or url.path == '/':
        raise ValueError('Invalid Web Push endpoint.')
    if host not in ('fcm.googleapis.com', 'updates.push.services.mozilla.com') and not host.endswith('.push.apple.com'):
        raise ValueError('Unsupported Web Push provider.')
    if host == 'fcm.googleapis.com' and not url.path.startswith('/fcm/send/'):
        raise ValueError('Invalid FCM endpoint.')
    if host == 'updates.push.services.mozilla.com' and not url.path.startswith(('/wpush/v1/', '/wpush/v2/', '/push/v1/')):
        raise ValueError('Invalid Mozilla Push endpoint.')
    return value


class PushKeys(BaseModel):
    model_config = ConfigDict(extra='forbid')

    auth: str = Field(max_length=24)
    p256dh: str = Field(max_length=90)

    @field_validator('auth')
    @classmethod
    def validate_auth(cls, value):
        if len(decode_base64url(value)) != 16:
            raise ValueError('Invalid subscription authentication key.')
        return value

    @field_validator('p256dh')
    @classmethod
    def validate_public_key(cls, value):
        key = decode_base64url(value)
        if len(key) != 65 or key[0] != 4:
            raise ValueError('Invalid subscription public key.')
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
        return value


class PushSubscription(BaseModel):
    model_config = ConfigDict(extra='forbid')

    endpoint: str = Field(max_length=2048)
    keys: PushKeys

    @field_validator('endpoint')
    @classmethod
    def allowed_provider(cls, value):
        return validate_endpoint(value)

    @property
    def identifier(self):
        return sha256(self.endpoint.encode()).hexdigest()


class PushStore:
    """Maintain one durable pending notification per subscribed device."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    subscription TEXT NOT NULL,
                    pending TEXT,
                    due REAL NOT NULL DEFAULT 0,
                    expires REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS subscriptions_owner ON subscriptions(owner);
                CREATE INDEX IF NOT EXISTS subscriptions_pending ON subscriptions(due) WHERE pending IS NOT NULL;
            ''')

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def subscribe(self, owner, subscription):
        with self.connect() as db:
            db.execute('''
                INSERT INTO subscriptions(id, owner, subscription) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET owner=excluded.owner, subscription=excluded.subscription,
                    pending=NULL, due=0, expires=0, attempts=0
                WHERE subscriptions.owner <> excluded.owner OR subscriptions.subscription <> excluded.subscription
            ''', (subscription.identifier, owner, subscription.model_dump_json()))

    def subscribed(self, owner, identifier):
        with self.connect() as db:
            return db.execute(
                'SELECT 1 FROM subscriptions WHERE id=? AND owner=?', (identifier, owner)
            ).fetchone() is not None

    def unsubscribe(self, owner, identifier):
        with self.connect() as db:
            db.execute('DELETE FROM subscriptions WHERE id=? AND owner=?', (identifier, owner))

    def enqueue(self, owner, card_id):
        now = time.time()
        with self.connect() as db:
            db.execute('''
                UPDATE subscriptions SET pending=?, due=?, expires=?, attempts=0 WHERE owner=?
            ''', (card_id, now, now + DELIVERY_TTL, owner))

    def claim(self, now):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE subscriptions SET pending=NULL WHERE pending IS NOT NULL AND expires<=?', (now,))
            claimed = db.execute('''
                SELECT * FROM subscriptions WHERE pending IS NOT NULL AND due<=? ORDER BY due LIMIT 1
            ''', (now,)).fetchone()
            if claimed:
                # Release a claim if the process stops before it saves the outcome.
                db.execute('UPDATE subscriptions SET due=? WHERE id=?', (now + 60, claimed['id']))
            return claimed

    def finish(self, claimed, status, now):
        identity = (claimed['id'], claimed['owner'], claimed['subscription'])
        with self.connect() as db:
            if status in (404, 410):
                db.execute('DELETE FROM subscriptions WHERE id=? AND owner=? AND subscription=?', identity)
                return

            match = identity + (claimed['pending'],)
            retryable = status is None or status == 429 or 500 <= status <= 599
            attempt = claimed['attempts']
            if retryable and attempt < len(RETRY_DELAYS) and now + RETRY_DELAYS[attempt] < claimed['expires']:
                db.execute('''
                    UPDATE subscriptions SET due=?, attempts=?
                    WHERE id=? AND owner=? AND subscription=? AND pending=?
                ''', (now + RETRY_DELAYS[attempt], attempt + 1, *match))
            else:
                db.execute('''
                    UPDATE subscriptions SET pending=NULL
                    WHERE id=? AND owner=? AND subscription=? AND pending=?
                ''', match)


class PushHTTPSession(requests.Session):
    def post(self, url, **kwargs):
        return super().post(url, allow_redirects=False, **kwargs)


class WebPush:
    def __init__(self, key, subject, store):
        self.key = key
        self.subject = subject
        self.store = store
        public = key.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        self.public_key = base64.urlsafe_b64encode(public).decode().rstrip('=')
        self.wake = asyncio.Event()

    @classmethod
    def load(cls):
        private = os.getenv('WEB_PUSH_VAPID_PRIVATE_KEY', '').strip()
        subject = os.getenv('WEB_PUSH_VAPID_SUBJECT', '').strip()
        if not private and not subject:
            return None
        try:
            if len(decode_base64url(private)) != 32 or not re.fullmatch(r'mailto:[^\s@]+@[^\s@]+', subject):
                raise ValueError('Invalid VAPID configuration.')
            key = Vapid.from_raw(private.encode('ascii'))
            store = PushStore(os.getenv('WEB_PUSH_DB_PATH', '/var/lib/anomaly-base/web-push.sqlite3'))
            return cls(key, subject, store)
        except (ValueError, OSError, sqlite3.Error):
            logger.warning('Web Push is unavailable. Check the VAPID configuration and database path.')
            return None

    async def enqueue(self, owner, card_id):
        try:
            await asyncio.to_thread(self.store.enqueue, owner, card_id)
        except sqlite3.Error:
            logger.warning('Could not queue Web Push for a saved notification.')
        else:
            self.wake.set()

    def send(self, claimed):
        try:
            subscription = json.loads(claimed['subscription'])
            validate_endpoint(subscription['endpoint'])
            with PushHTTPSession() as session:
                session.trust_env = False
                response = webpush(
                    subscription_info=subscription,
                    data=json.dumps({'tag': 'anomaly-' + claimed['pending']}),
                    vapid_private_key=self.key,
                    vapid_claims={'sub': self.subject},
                    ttl=max(1, int(claimed['expires'] - time.time())),
                    timeout=6,
                    headers={'Urgency': 'normal'},
                    requests_session=session,
                )
            return response.status_code
        except WebPushException as exc:
            return exc.response.status_code if exc.response is not None else None
        except requests.RequestException:
            return None
        except (ValueError, KeyError, TypeError):
            logger.warning('Removed an invalid Web Push subscription.')
            return 410

    async def run(self):
        while True:
            self.wake.clear()
            try:
                claimed = await asyncio.to_thread(self.store.claim, time.time())
                if claimed:
                    status = await asyncio.to_thread(self.send, claimed)
                    await asyncio.to_thread(self.store.finish, claimed, status, time.time())
                    if status is not None and status not in (404, 410) and not 200 <= status < 300:
                        logger.warning('Web Push provider returned HTTP {}.', status)
                    continue
            except sqlite3.Error:
                logger.warning('Web Push delivery storage is unavailable.')
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass
