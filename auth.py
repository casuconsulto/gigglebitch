"""community identity — per-user sessions, provider linking, webauthn.

spec: specs/community-design.md §3 (settled in full). the api had no
per-user session before this; the shared bearer token
(require_api_token) still gates non-community writes, and per-user
sessions gate only publishing and commenting (steps 3 and 7, not
this step) — this module is the mechanism those steps will use.

sessions: a random 32-byte urlsafe token, sha256-hashed at rest,
30-day expiry. a 401 means re-login.
webauthn: rp id casuconsulto.click so credentials work across
subdomains, rp name gigglebitch, origin https://glitch.casuconsulto.click
— all overridable by env (GIGGLE_AUTH_RP_ID / _RP_NAME / _ORIGIN /
_FRONTEND_URL, default frontend https://glitch.casuconsulto.click).
oauth: discord, github, google — authorization-code flow, credentials
from env (DISCORD_CLIENT_ID/SECRET etc). no credentials exist on the
box yet: unconfigured providers report configured=false and their
login endpoints 503. callback base is https://api.casuconsulto.click
(env GIGGLE_AUTH_API_URL) — register
https://api.casuconsulto.click/auth/{discord|github|google}/callback
with each provider app.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone

# one-box wave4 thinning: httpx (+4mb) and webauthn/cryptography
# (+12mb) load on first oauth/passkey use, not at api import. the
# resident process serves health/presets/render without them.
def _httpx():
    import httpx
    return httpx

def _webauthn():
    import webauthn
    return webauthn

def _descriptor(credential_id_b64url):
    from webauthn.helpers.structs import PublicKeyCredentialDescriptor
    return PublicKeyCredentialDescriptor(id=base64url_to_bytes(credential_id_b64url))

def base64url_to_bytes(data):
    if isinstance(data, str):
        data = data.encode("ascii")
    return base64.urlsafe_b64decode(data + b"=" * (-len(data) % 4))

import store as _store
import mailer as mailer_mod
from store import StoreError, now_iso

HANDLE_RE = re.compile(r"^[a-z0-9_]{3,32}$")
SESSION_TTL = timedelta(days=30)
CHALLENGE_TTL = timedelta(minutes=5)
EXCHANGE_TTL = timedelta(minutes=5)
MERGE_TTL = timedelta(hours=1)
OAUTH_STATE_TTL = timedelta(minutes=10)
VERIFY_TTL = timedelta(hours=24)
MIN_PASSWORD_LEN = 8
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# scrypt, stdlib only — no bcrypt/argon2 in the venv, and no new
# dependency: per-user 16-byte salt, n=16384, r=8, p=1, dklen=32.
SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN = 16384, 8, 1, 32

PROVIDERS = ("discord", "github", "google")
PROVIDER_ENV = {
    "discord": ("DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET"),
    "github": ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET"),
    "google": ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
}


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------- config ----------

def rp_id() -> str:
    return os.environ.get("GIGGLE_AUTH_RP_ID", "casuconsulto.click")


def rp_name() -> str:
    return os.environ.get("GIGGLE_AUTH_RP_NAME", "gigglebitch")


def origin() -> str:
    return os.environ.get("GIGGLE_AUTH_ORIGIN", "https://glitch.casuconsulto.click")


def frontend_url() -> str:
    return os.environ.get("GIGGLE_AUTH_FRONTEND_URL", "https://glitch.casuconsulto.click")


def api_url() -> str:
    return os.environ.get("GIGGLE_AUTH_API_URL", "https://api.casuconsulto.click")


def provider_configured(provider: str) -> bool:
    id_var, secret_var = PROVIDER_ENV[provider]
    return bool(os.environ.get(id_var)) and bool(os.environ.get(secret_var))


def providers_status() -> list[dict]:
    return [{"provider": p, "configured": provider_configured(p)} for p in PROVIDERS]


# ---------- handles ----------

def validate_handle(handle: str | None) -> str:
    """3–32 chars, [a-z0-9_], lowercase. raises AuthError(400)."""
    handle = (handle or "").strip().lower()
    if not HANDLE_RE.match(handle):
        raise AuthError(
            "handle must be 3-32 lowercase letters, digits, or underscores", 400)
    return handle


def derive_handle(username: str | None, provider: str) -> str:
    """a handle for an oauth-created account, from the provider's
    username: sanitised, and uniquified with a numeric suffix if
    taken. first-come-first-served — never claims a taken handle."""
    base = re.sub(r"[^a-z0-9_]", "", (username or "").strip().lower())[:28]
    if len(base) < 3:
        base = (provider + "_" + base)[:28]
    if len(base) < 3:
        base = "user_" + secrets.token_hex(2)
    candidate = base
    n = 2
    while _store.get_account_by_handle(candidate) is not None:
        candidate = f"{base[:28]}{n}"[:32]
        n += 1
        if n > 9999:
            candidate = "user_" + secrets.token_hex(4)
            break
    return candidate


def hash_password(password: str) -> tuple[str, str]:
    """scrypt hash of a password. returns (salt_hex, hash_hex) — the
    salt is per-user random, the plaintext is never stored."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                            n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN)
    return salt.hex(), digest.hex()


def check_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    """constant-time check of a password against a stored hash."""
    try:
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except ValueError:
        return False
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                            n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN)
    return hmac.compare_digest(digest, expected)


def validate_email(email: str | None) -> str:
    """lowercased, must look like an address. raises AuthError(400)."""
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise AuthError("email must look like an email address", 400)
    return email


# ---------- sessions ----------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_session(account_id: str) -> str:
    """create a session, return the plain token (shown once)."""
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + SESSION_TTL).isoformat()
    _store.create_session(account_id, _hash_token(token), expires)
    return token


def session_account_from_token(token: str | None) -> dict | None:
    """resolve a bearer token to its account, or None. expired
    sessions resolve to None (a 401 means re-login). touches
    last_used_at on a hit."""
    if not token:
        return None
    row = _store.get_session(_hash_token(token))
    if row is None:
        return None
    if row["expires_at"] < now_iso():
        return None
    account = _store.get_account(row["account_id"])
    if account is None:
        return None
    _store.touch_session(row["token_hash"])
    return account


def revoke_token(token: str | None) -> bool:
    """revoke one session by its plain token."""
    if not token:
        return False
    return _store.revoke_session(_hash_token(token))


def bearer_token(request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):].strip() or None
    return None


def require_session(request) -> dict:
    """the account behind the request's bearer session, or 401."""
    account = session_account_from_token(bearer_token(request))
    if account is None:
        raise AuthError("missing, invalid, or expired session — log in again", 401)
    return account


def require_verified_session(request) -> dict:
    """the account behind the request's bearer session, verified.
    passkey/oauth accounts are verified by construction, so this
    only ever bites on an email account between registration and
    verification — and no session is issued to an unverified account
    in the first place, so this is defence in depth. the
    publishing/commenting steps use this, not require_session."""
    account = require_session(request)
    if not account.get("email_verified", True):
        raise AuthError(
            "email not verified — check your inbox or resend the verification email", 403)
    return account


def account_public(account: dict) -> dict:
    return {"id": account["id"], "handle": account["handle"],
            "created_at": account["created_at"],
            "verified": bool(account.get("email_verified", True))}


def account_detail(account: dict) -> dict:
    cred = _store.get_credential(account["id"])
    return {
        "account": account_public(account),
        "providers": _store.list_account_providers(account["id"]),
        "passkeys": _store.list_passkeys(account["id"]),
        "email": cred["email"] if cred else None,
    }


def account_owner_ids(account: dict) -> list[str]:
    """every owner id an account's library/preset rows may be keyed
    under: its account id, plus a linked discord snowflake (§3.5 —
    the link attaches existing snowflake-keyed rows, no migration)."""
    return _store.account_owner_ids(account["id"])


# ---------- webauthn ----------

def _challenge_expiry() -> str:
    return (datetime.now(timezone.utc) + CHALLENGE_TTL).isoformat()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _challenge_from_credential(credential: dict) -> str:
    """the challenge a ceremony credential answers: base64url, from
    its clientDataJSON."""
    try:
        resp = credential["response"]
        client_data = json.loads(base64url_to_bytes(resp["clientDataJSON"]))
        return client_data["challenge"]
    except Exception:
        raise AuthError("credential is missing its challenge", 400)


def passkey_register_begin(handle: str, current_account: dict | None) -> dict:
    """registration options. if authed, the new passkey attaches to
    that account; if not, a new account is created (with this handle)
    when the ceremony finishes."""
    handle = validate_handle(handle)
    if current_account is not None:
        account_id = current_account["id"]
        user_name = current_account["handle"]
        exclude = [
            _descriptor(pk["credential_id"])
            for pk in _store.list_passkey_rows(account_id)
        ]
    else:
        if _store.get_account_by_handle(handle) is not None:
            raise AuthError(f"handle {handle!r} is already taken", 409)
        account_id = _store.new_account_id()
        user_name = handle
        exclude = []
    options = _webauthn().generate_registration_options(
        rp_id=rp_id(), rp_name=rp_name(), user_name=user_name,
        user_id=account_id.encode("utf-8"), user_display_name=handle,
        exclude_credentials=exclude or None,
    )
    options_json = json.loads(_webauthn().options_to_json(options))
    challenge = options_json["challenge"]
    _store.save_challenge(
        challenge, "register",
        current_account["id"] if current_account else None,
        handle, _challenge_expiry(),
        json.dumps({"account_id": account_id, "options": options_json}),
    )
    return options_json


def passkey_register_finish(credential: dict) -> tuple[dict, str]:
    """verify the registration, create/attach the account, issue a
    session. returns (account, session_token)."""
    if not isinstance(credential, dict):
        raise AuthError("credential must be a json object", 400)
    challenge = _challenge_from_credential(credential)
    row = _store.get_challenge(challenge)
    if row is None or row["purpose"] != "register":
        raise AuthError("unknown or stale registration challenge — start again", 400)
    if row["expires_at"] < now_iso():
        _store.delete_challenge(challenge)
        raise AuthError("registration challenge expired — start again", 400)
    data = json.loads(row["data"])
    try:
        verified = _webauthn().verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=rp_id(),
            expected_origin=origin(),
        )
    except Exception as e:
        raise AuthError(f"passkey registration failed: {e}", 400)
    if row["account_id"]:
        account = _store.get_account(row["account_id"])
        if account is None:
            raise AuthError("account for this registration no longer exists", 400)
    else:
        try:
            account = _store.create_account(row["handle"], account_id=data["account_id"])
        except StoreError as e:
            raise AuthError(str(e), e.status)
    transports = credential.get("transports")
    _store.add_passkey(
        account["id"],
        _b64url(verified.credential_id),
        # standard base64 WITH padding — the login path decodes it with
        # plain base64.b64decode, which needs the padding (and the
        # urlsafe alphabet would silently corrupt it).
        base64.b64encode(verified.credential_public_key).decode("ascii"),
        sign_count=verified.sign_count,
        transports=",".join(transports) if isinstance(transports, list) else None,
    )
    _store.delete_challenge(challenge)
    return account, issue_session(account["id"])


def passkey_login_begin(handle: str) -> dict:
    """authentication options for a handle. v1 needs the handle —
    no usernameless login."""
    handle = validate_handle(handle)
    account = _store.get_account_by_handle(handle)
    if account is None:
        raise AuthError(f"no account with handle {handle!r}", 404)
    rows = _store.list_passkey_rows(account["id"])
    if not rows:
        raise AuthError("this account has no passkeys — sign in another way", 400)
    options = _webauthn().generate_authentication_options(
        rp_id=rp_id(),
        allow_credentials=[
            _descriptor(pk["credential_id"])
            for pk in rows
        ],
    )
    options_json = json.loads(_webauthn().options_to_json(options))
    _store.save_challenge(
        options_json["challenge"], "login", account["id"], handle,
        _challenge_expiry(), json.dumps({"options": options_json}),
    )
    return options_json


def passkey_login_finish(credential: dict) -> tuple[dict, str]:
    """verify the assertion, bump the sign count, issue a session."""
    if not isinstance(credential, dict):
        raise AuthError("credential must be a json object", 400)
    challenge = _challenge_from_credential(credential)
    row = _store.get_challenge(challenge)
    if row is None or row["purpose"] != "login":
        raise AuthError("unknown or stale login challenge — start again", 400)
    if row["expires_at"] < now_iso():
        _store.delete_challenge(challenge)
        raise AuthError("login challenge expired — start again", 400)
    account = _store.get_account(row["account_id"])
    if account is None:
        raise AuthError("account for this login no longer exists", 400)
    try:
        credential_id = _b64url(base64url_to_bytes(credential["id"]))
    except Exception:
        raise AuthError("credential has no usable id", 400)
    stored = _store.get_passkey(credential_id)
    if stored is None or stored["account_id"] != account["id"]:
        raise AuthError("unknown passkey for this account", 400)
    try:
        verified = _webauthn().verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge),
            expected_rp_id=rp_id(),
            expected_origin=origin(),
            credential_public_key=base64.b64decode(stored["public_key"]),
            credential_current_sign_count=stored["sign_count"],
        )
    except Exception as e:
        raise AuthError(f"passkey login failed: {e}", 400)
    _store.update_passkey_sign_count(credential_id, verified.new_sign_count)
    _store.delete_challenge(challenge)
    return account, issue_session(account["id"])


# ---------- email + password (spec §3.8) ----------

def verify_link(token: str) -> str:
    """the frontend link the mail carries: the frontend reads
    ?verify= and posts the token to /auth/verify. the api serves no
    redirect of its own, so the token never lands in the api's
    access logs as a query string."""
    return f"{frontend_url()}/?verify={token}"


def _issue_verification_token(account_id: str) -> str:
    """a fresh single-use token (24h), stored only as its hash."""
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + VERIFY_TTL).isoformat()
    _store.create_verification_token(account_id, _hash_token(token), expires)
    return token


def register_email(handle: str, email: str, password: str) -> dict:
    """create an unverified account + credential, send the
    verification mail. returns {"account", "email", "verified"} —
    no session token: an unverified account holds no usable session.
    raises AuthError(503) when the mailer is not configured, before
    creating anything. if the mail fails to send, the account is
    rolled back and it 502s — a half-created account with no mail
    is worse than no account."""
    if not mailer_mod.mailer_configured():
        raise AuthError("email verification is not configured yet", 503)
    handle = validate_handle(handle)
    email = validate_email(email)
    if len(password or "") < MIN_PASSWORD_LEN:
        raise AuthError(
            f"password must be at least {MIN_PASSWORD_LEN} characters", 400)
    if _store.get_account_by_handle(handle) is not None:
        raise AuthError(f"handle {handle!r} is already taken", 409)
    if _store.get_credential_by_email(email) is not None:
        raise AuthError(
            "an account with this email already exists — "
            "log in, or resend the verification email", 409)
    try:
        account = _store.create_account(handle, email_verified=False)
    except StoreError as e:
        raise AuthError(str(e), e.status)
    try:
        salt, password_hash = hash_password(password)
        _store.create_credential(account["id"], email, salt, password_hash)
        token = _issue_verification_token(account["id"])
        mailer_mod.send_verification_email(email, verify_link(token))
    except StoreError as e:
        _store.delete_account(account["id"])
        raise AuthError(str(e), e.status)
    except mailer_mod.MailerError as e:
        _store.delete_account(account["id"])
        raise AuthError(f"could not send the verification email: {e}", 502)
    return {"account": account_public(account), "email": email, "verified": False}


def verify_email(token: str) -> tuple[dict, str]:
    """consume a verification token, mark the account verified, issue
    a session. returns (account, session_token)."""
    row = _store.consume_verification_token(_hash_token(token or ""))
    if row is None:
        raise AuthError(
            "verification link unknown, expired, or already used — "
            "ask for a fresh one", 400)
    account = _store.get_account(row["account_id"])
    if account is None:
        raise AuthError("account for this verification no longer exists", 400)
    account = _store.set_account_verified(account["id"])
    return account, issue_session(account["id"])


def login_email(email: str, password: str) -> tuple[dict, str]:
    """email + password login. a wrong password is 401 and never says
    whether the email exists; a right password on an unverified
    account is 403. returns (account, session_token)."""
    cred = _store.get_credential_by_email(validate_email(email))
    if cred is None or not check_password(password or "", cred["salt"],
                                          cred["password_hash"]):
        raise AuthError("email or password is incorrect", 401)
    account = _store.get_account(cred["account_id"])
    if account is None:
        raise AuthError("email or password is incorrect", 401)
    if not account.get("email_verified", True):
        raise AuthError(
            "email not verified — check your inbox or resend the verification email", 403)
    return account, issue_session(account["id"])


def resend_verification(email: str) -> None:
    """send a fresh verification mail for an unverified account.
    always silent success at the route level — it never reveals
    whether the email exists. the 503 is raised before any lookup,
    so an unconfigured mailer leaks nothing either. a failing relay
    is swallowed here (unlike register): a 502 would reveal the
    address exists."""
    if not mailer_mod.mailer_configured():
        raise AuthError("email verification is not configured yet", 503)
    cred = _store.get_credential_by_email(validate_email(email))
    if cred is None:
        return
    account = _store.get_account(cred["account_id"])
    if account is None or account.get("email_verified", True):
        return
    _store.invalidate_verification_tokens(account["id"])
    token = _issue_verification_token(account["id"])
    try:
        mailer_mod.send_verification_email(cred["email"], verify_link(token))
    except mailer_mod.MailerError:
        return


# ---------- oauth ----------

def callback_url(provider: str) -> str:
    return f"{api_url()}/auth/{provider}/callback"


def _oauth_state(mode: str, account_id: str | None, provider: str) -> str:
    state = secrets.token_urlsafe(32)
    _store.save_challenge(
        state, "oauth_state", account_id, None,
        (datetime.now(timezone.utc) + OAUTH_STATE_TTL).isoformat(),
        json.dumps({"mode": mode, "provider": provider}),
    )
    return state


def authorize_url(provider: str, mode: str, account_id: str | None = None) -> str:
    """the provider authorize url for a login or link flow. the state
    is a db row, not a signed blob — the callback looks it up, so a
    restart between authorize and callback does not break the flow."""
    if provider not in PROVIDERS:
        raise AuthError(f"unknown provider {provider!r}", 404)
    if not provider_configured(provider):
        raise AuthError(f"provider {provider} is not configured", 503)
    id_var, _ = PROVIDER_ENV[provider]
    client_id = os.environ[id_var]
    redirect = callback_url(provider)
    state = _oauth_state(mode, account_id, provider)
    if provider == "discord":
        base, scope = "https://discord.com/oauth2/authorize", "identify"
    elif provider == "github":
        base, scope = "https://github.com/login/oauth/authorize", "read:user"
    else:
        base, scope = "https://accounts.google.com/o/oauth2/v2/auth", "openid profile"
    params = {
        "client_id": client_id, "redirect_uri": redirect,
        "response_type": "code", "scope": scope, "state": state,
    }
    if provider == "google":
        params["access_type"] = "online"
    return base + "?" + urllib.parse.urlencode(params)


def _exchange_code(provider: str, code: str) -> dict:
    """exchange the authorization code for the provider's user.
    returns (provider_user_id, username). raises AuthError on any
    failure — the provider's error is surfaced, not swallowed."""
    id_var, secret_var = PROVIDER_ENV[provider]
    client_id, client_secret = os.environ[id_var], os.environ[secret_var]
    redirect = callback_url(provider)
    try:
        with _httpx().Client(timeout=15) as c:
            if provider == "discord":
                token_resp = c.post(
                    "https://discord.com/api/oauth2/token",
                    data={"client_id": client_id, "client_secret": client_secret,
                          "grant_type": "authorization_code", "code": code,
                          "redirect_uri": redirect},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                token_resp.raise_for_status()
                access = token_resp.json()["access_token"]
                user_resp = c.get("https://discord.com/api/users/@me",
                                  headers={"Authorization": f"Bearer {access}"})
                user_resp.raise_for_status()
                user = user_resp.json()
                return {"provider_user_id": str(user["id"]),
                        "provider_username": user.get("username")}
            if provider == "github":
                token_resp = c.post(
                    "https://github.com/login/oauth/access_token",
                    data={"client_id": client_id, "client_secret": client_secret,
                          "code": code, "redirect_uri": redirect},
                    headers={"Accept": "application/json"},
                )
                token_resp.raise_for_status()
                access = token_resp.json()["access_token"]
                user_resp = c.get("https://api.github.com/user",
                                  headers={"Authorization": f"Bearer {access}",
                                           "Accept": "application/vnd.github+json"})
                user_resp.raise_for_status()
                user = user_resp.json()
                return {"provider_user_id": str(user["id"]),
                        "provider_username": user.get("login")}
            # google
            token_resp = c.post(
                "https://oauth2.googleapis.com/token",
                data={"client_id": client_id, "client_secret": client_secret,
                      "grant_type": "authorization_code", "code": code,
                      "redirect_uri": redirect},
            )
            token_resp.raise_for_status()
            access = token_resp.json()["access_token"]
            user_resp = c.get("https://openidconnect.googleapis.com/v1/userinfo",
                              headers={"Authorization": f"Bearer {access}"})
            user_resp.raise_for_status()
            user = user_resp.json()
            return {"provider_user_id": str(user["sub"]),
                    "provider_username": user.get("name") or user.get("email")}
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"{provider} sign-in failed: {e}", 502)


def issue_exchange_code(account_id: str) -> str:
    """a one-time code the frontend trades for a session (5 min)."""
    code = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + EXCHANGE_TTL).isoformat()
    _store.create_exchange_code(account_id, _hash_token(code), expires)
    return code


def consume_exchange_code(code: str) -> dict:
    row = _store.consume_exchange_code(_hash_token(code))
    if row is None:
        raise AuthError("exchange code unknown, expired, or already used", 400)
    account = _store.get_account(row["account_id"])
    if account is None:
        raise AuthError("account for this exchange code no longer exists", 400)
    return account


def oauth_callback(provider: str, code: str | None, state: str | None) -> dict:
    """resolve a provider callback. returns one of:
    {"kind": "login", "account": account} — issue an exchange code;
    {"kind": "merge", "merge_token": token} — the provider is already
    linked to a DIFFERENT account, so the frontend offers a merge.
    raises AuthError on a bad state, a failed exchange, or a missing code."""
    if provider not in PROVIDERS:
        raise AuthError(f"unknown provider {provider!r}", 404)
    # no configured check here: the code exchange below is the real
    # gate (without credentials it fails with a 502), and a callback
    # can only carry a real code if the provider was configured when
    # the user authorized. the login/link endpoints are where an
    # unconfigured provider 503s.
    if not code or not state:
        raise AuthError("callback is missing its code or state", 400)
    state_row = _store.get_challenge(state)
    if state_row is None or state_row["purpose"] != "oauth_state":
        raise AuthError("unknown or stale oauth state — start again", 400)
    if state_row["expires_at"] < now_iso():
        _store.delete_challenge(state)
        raise AuthError("oauth state expired — start again", 400)
    state_data = json.loads(state_row["data"])
    if state_data.get("provider") != provider:
        raise AuthError("oauth state does not match this provider", 400)
    _store.delete_challenge(state)
    mode = state_data.get("mode")
    link_account_id = state_row["account_id"]
    who = _exchange_code(provider, code)
    provider_user_id, username = who["provider_user_id"], who["provider_username"]
    existing = _store.get_provider_link(provider, provider_user_id)
    if mode == "link":
        account = _store.get_account(link_account_id) if link_account_id else None
        if account is None:
            raise AuthError("link flow lost its account — sign in and try again", 400)
        if existing is None:
            _store.link_provider(account["id"], provider, provider_user_id, username)
            return {"kind": "login", "account": account}
        if existing["account_id"] == account["id"]:
            return {"kind": "login", "account": account}
        # already linked elsewhere: offer a merge, do not link.
        token = secrets.token_urlsafe(32)
        _store.create_merge_token(
            _hash_token(token), existing["account_id"], provider, provider_user_id,
            (datetime.now(timezone.utc) + MERGE_TTL).isoformat(),
        )
        return {"kind": "merge", "merge_token": token, "account": account}
    # login mode: first sign-in creates the account (§3.6).
    if existing is not None:
        account = _store.get_account(existing["account_id"])
        if account is None:
            raise AuthError("linked account no longer exists", 400)
        return {"kind": "login", "account": account}
    account = _store.create_account(derive_handle(username, provider))
    _store.link_provider(account["id"], provider, provider_user_id, username)
    return {"kind": "login", "account": account}


def confirm_merge(current_account: dict, merge_token: str) -> dict:
    """confirm a merge offer: the other account's providers, passkeys,
    library rows, and presets move to the current account; the other
    account is deleted. returns the current account."""
    row = _store.get_merge_token(_hash_token(merge_token))
    if row is None:
        raise AuthError("unknown merge token", 400)
    if row["expires_at"] < now_iso():
        _store.delete_merge_token(_hash_token(merge_token))
        raise AuthError("merge token expired — start the link again", 400)
    other_id = row["account_id"]
    if other_id == current_account["id"]:
        _store.delete_merge_token(_hash_token(merge_token))
        return current_account
    other = _store.get_account(other_id)
    if other is None:
        _store.delete_merge_token(_hash_token(merge_token))
        raise AuthError("the account to merge no longer exists", 400)
    _store.merge_accounts(other_id, current_account["id"])
    _store.delete_merge_token(_hash_token(merge_token))
    return _store.get_account(current_account["id"])
