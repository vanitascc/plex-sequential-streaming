"""Sign in with Plex (PIN flow) + signed session cookies."""
import base64
import hashlib
import hmac
import json
import logging
import time
import xml.etree.ElementTree as ET
from urllib.parse import quote, urlencode

import aiohttp

log = logging.getLogger("pss.auth")

PLEX_TV = "https://plex.tv/api/v2"
PRODUCT = "Plex Sequential Streaming"
COOKIE = "pss_session"
SESSION_DAYS = 30
PIN_TTL = 900


class AuthError(Exception):
    pass


class PlexAuth:
    def __init__(self, secret: str, plex_url: str, allow: str):
        self.secret = secret.encode()
        self.plex_url = plex_url.rstrip("/")
        self.allow = allow                      # "shared" (anyone with access to the server) | "owner"
        self.client_id = "pss-" + hashlib.sha256(self.secret + b"plex-client").hexdigest()[:24]
        self.machine_id: str | None = None
        self._pins: dict[int, float] = {}       # pins we created -> created time
        self._session: aiohttp.ClientSession | None = None

    def _headers(self, token: str | None = None) -> dict:
        h = {"Accept": "application/json", "X-Plex-Product": PRODUCT, "X-Plex-Client-Identifier": self.client_id,
             "X-Plex-Device-Name": PRODUCT, "X-Plex-Platform": "Web"}
        if token:
            h["X-Plex-Token"] = token
        return h

    async def start(self):
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        await self._load_machine_id()

    async def close(self):
        if self._session:
            await self._session.close()

    async def _load_machine_id(self):
        try:
            async with self._session.get(f"{self.plex_url}/identity") as r:
                root = ET.fromstring(await r.text())
                self.machine_id = root.attrib.get("machineIdentifier")
            log.info("Plex server machineIdentifier: %s", self.machine_id)
        except Exception as e:  # noqa: BLE001
            log.warning("could not read Plex server identity from %s: %s", self.plex_url, e)

    # ---------- PIN flow ----------

    async def create_pin(self, forward_url: str | None) -> dict:
        async with self._session.post(f"{PLEX_TV}/pins", params={"strong": "true"}, headers=self._headers()) as r:
            if r.status not in (200, 201):
                raise AuthError(f"plex.tv refused to create a PIN ({r.status})")
            pin = await r.json()
        now = time.time()
        self._pins = {k: v for k, v in self._pins.items() if now - v < PIN_TTL}
        self._pins[pin["id"]] = now
        q = {"clientID": self.client_id, "code": pin["code"], "context[device][product]": PRODUCT}
        if forward_url:
            q["forwardUrl"] = forward_url
        return {"id": pin["id"], "url": "https://app.plex.tv/auth#?" + urlencode(q, quote_via=quote)}

    async def check_pin(self, pin_id: int) -> dict | None:
        """Returns the authorised user once the PIN is claimed, None while still pending."""
        if pin_id not in self._pins:
            raise AuthError("Unknown or expired sign-in attempt. Please try again.")
        async with self._session.get(f"{PLEX_TV}/pins/{pin_id}", headers=self._headers()) as r:
            if r.status == 404:
                self._pins.pop(pin_id, None)
                raise AuthError("Sign-in expired. Please try again.")
            data = await r.json()
        token = data.get("authToken")
        if not token:
            return None
        self._pins.pop(pin_id, None)
        return await self.authorise(token)

    async def authorise(self, token: str) -> dict:
        async with self._session.get(f"{PLEX_TV}/user", headers=self._headers(token)) as r:
            if r.status != 200:
                raise AuthError("Plex didn't accept the sign-in.")
            user = await r.json()
        if not self.machine_id:
            await self._load_machine_id()
            if not self.machine_id:
                raise AuthError("Can't reach your Plex server to check access.")
        async with self._session.get(f"{PLEX_TV}/resources", params={"includeHttps": "1"},
                                     headers=self._headers(token)) as r:
            resources = await r.json() if r.status == 200 else []
        server = next((s for s in resources if s.get("clientIdentifier") == self.machine_id), None)
        if not server:
            raise AuthError(f"{user.get('username') or 'This account'} doesn't have access to this Plex server.")
        owner = bool(server.get("owned"))
        if self.allow == "owner" and not owner:
            raise AuthError("Only the Plex server owner can use Plex Sequential Streaming.")
        log.info("signed in: %s (%s)", user.get("username"), "owner" if owner else "shared user")
        return {"id": user.get("id"), "name": user.get("title") or user.get("username"),
                "thumb": user.get("thumb"), "owner": owner, "via": "plex"}

    # ---------- session cookie ----------

    def make_cookie(self, user: dict) -> str:
        payload = dict(user, exp=int(time.time()) + SESSION_DAYS * 86400)
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        sig = hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def read_cookie(self, value: str | None) -> dict | None:
        if not value or "." not in value:
            return None
        body, sig = value.rsplit(".", 1)
        if not hmac.compare_digest(sig, hmac.new(self.secret, body.encode(), hashlib.sha256).hexdigest()):
            return None
        try:
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except ValueError:
            return None
        return data if data.get("exp", 0) > time.time() else None
