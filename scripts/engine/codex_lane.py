#!/usr/bin/env python3
"""OpenAI Codex (ChatGPT-subscription) lane — client for the flat router proxy.

t_983e7570 (T3 of the openai_codex lane). The registry skeleton (sold-gate,
``PROVIDER_MODELS``/``PROVIDER_TIER``/``_SEED_RATES``/``_FLAT_RATE_PROVIDERS``/
``_PROVIDER_MODEL_NAMES``/dispatch arm) landed with t_c6be1643; this module is
the *client* that arm calls. Design authority:
``~/reports/router/openai-codex-lane-spec.md`` (T1, t_08b3ed11).

WHY A REUSABLE MODULE, NOT AN ARM-LOCAL CONVERTER
-------------------------------------------------
The chat.completions -> Responses translation below is needed in **two**
directions: outbound (router -> ``chatgpt.com/backend-api/codex``, this lane)
and inbound (Codex CLI -> router, whose ``wire_api`` accepts exactly one value,
``responses``). Implementing it once here means the inbound edge — if the
operator ever wants it — costs a thin HTTP handler, not a second translator.
The outbound arm is the deliverable; nothing here depends on the inbound edge.

WHY NEVER THE ``openai`` SDK
----------------------------
The proxy's venv pins ``openai==2.24.0``, whose ``responses.stream()`` calls
``_make_tools(tools)`` unguarded and raises ``TypeError: 'NoneType' object is
not iterable`` when there are no tools (agent/transports/codex.py:351-358,
upstream #32892). The Hermes image_gen plugin already talks to this endpoint
with raw httpx for exactly this class of reason. This module uses stdlib
``urllib`` only, so the proxy gains no new dependency at all.

WHY THE HOLDER IS *NOT* A SECOND OAUTH SESSION
----------------------------------------------
Codex OAuth refresh tokens are **single-use**: a second refresher on the same
account invalidates the first one's token family (Hermes states this at
``hermes_cli/auth.py:3951-3955`` and deliberately keeps its own session
separate from the Codex CLI). This holder therefore does not mint a parallel
credential: it reads and writes **the same** ``~/.hermes/auth.json`` that the
Hermes CLI uses, under the **same** sibling ``.lock`` file and the same
``flock`` discipline (``hermes_cli/auth.py:_file_lock``/``_auth_store_lock``),
with a double-checked refresh inside the lock. N concurrent callers — in-process
threads *and* other Hermes processes — produce exactly one token-endpoint call;
the rest observe the fresh token and skip.

The deployment invariant on top of that (``auth.py:3598-3604``) still holds:
**no Hermes profile may hold a Codex OAuth for the same account at the same
time as another profile.** Sharing one store keeps the *proxy* from being the
second holder; two *profiles* logged into the same ChatGPT account is still an
operator-level misconfiguration, not something this module can detect locally.
"""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Iterator

__all__ = [
    "CODEX_BASE_URL",
    "CODEX_OAUTH_TOKEN_URL",
    "CODEX_OAUTH_CLIENT_ID",
    "CODEX_ACCESS_TOKEN_REFRESH_SKEW_SECONDS",
    "CodexAuthUnavailable",
    "CodexRequestError",
    "CodexOAuthHolder",
    "default_holder",
    "codex_account_id",
    "jwt_is_expiring",
    "codex_headers",
    "messages_to_responses_input",
    "chat_request_to_responses",
    "responses_to_chat_completion",
    "usage_from_responses",
    "CodexStreamTranslator",
    "sanitize_codex_tool_schemas",
]


# ── endpoint + OAuth constants (mirrors hermes_cli/auth.py) ──────────────────
#: Overridable so a future planner/relay endpoint does not need a code change.
CODEX_BASE_URL = os.environ.get(
    "HERMES_CODEX_BASE_URL", "https://chatgpt.com/backend-api/codex"
).rstrip("/")

CODEX_OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_OAUTH_USER_AGENT = "hermes-cli/1.0 (zai-proxy codex lane)"

#: Refresh this long before the JWT ``exp`` (auth.py:149).
CODEX_ACCESS_TOKEN_REFRESH_SKEW_SECONDS = 120

#: JWT claim namespace carrying ``chatgpt_account_id``.
_ACCOUNT_ID_CLAIM = "https://api.openai.com/auth"

#: Responses item id cap (the API rejects longer ones with a non-retryable 400).
_MAX_ITEM_ID_LEN = 64

#: ``prompt_cache_key`` is capped at 64 chars by the backend.
_MAX_PROMPT_CACHE_KEY_LEN = 64


class CodexAuthUnavailable(Exception):
    """No usable Codex credential, or the refresh failed.

    ``relogin_required`` mirrors Hermes' ``AuthError`` semantics: a terminal
    failure (``invalid_grant``/``refresh_token_reused``/401/403) means the
    operator must re-run ``hermes auth add openai-codex --type oauth``; a
    non-terminal one (HTTP 429) means the stored refresh token is still good and
    a later attempt may succeed.
    """

    def __init__(self, message: str, *, code: str = "codex_auth_unavailable",
                 relogin_required: bool = False, retryable: bool = True):
        super().__init__(message)
        self.code = code
        self.relogin_required = relogin_required
        self.retryable = retryable


class CodexRequestError(Exception):
    """The chat request could not be translated / is not representable."""


# ── JWT helpers ─────────────────────────────────────────────────────────────

def decode_jwt_claims(token: str) -> dict:
    """Best-effort decode of a JWT payload. Returns {} for anything malformed."""
    if not isinstance(token, str):
        return {}
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def codex_account_id(access_token: str) -> str | None:
    """``chatgpt_account_id`` from the JWT, or None.

    Second best-effort source is ``tokens["account_id"]`` in auth.json; the JWT
    is canonical (auth.py:4259-4265, agent/auxiliary_client.py:1222).
    """
    claims = decode_jwt_claims(access_token)
    acct = (claims.get(_ACCOUNT_ID_CLAIM) or {}).get("chatgpt_account_id")
    if isinstance(acct, str) and acct.strip():
        return acct.strip()
    sub = claims.get("sub")
    return sub.strip() if isinstance(sub, str) and sub.strip() else None


def jwt_is_expiring(access_token: str, skew_seconds: int = CODEX_ACCESS_TOKEN_REFRESH_SKEW_SECONDS) -> bool:
    """True when the token is expired or inside the refresh skew.

    A token with no readable ``exp`` is treated as *not* expiring: an opaque
    token still gets its chance at the backend, and a genuine 401 there is a
    clearer signal than an infinite refresh loop here.
    """
    claims = decode_jwt_claims(access_token)
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        return False
    try:
        return float(exp) <= (time.time() + max(0, int(skew_seconds)))
    except Exception:
        return False


# ── auth.json single-flight holder ──────────────────────────────────────────

def _default_auth_path() -> Path:
    override = os.environ.get("HERMES_CODEX_AUTH_PATH") or os.environ.get("HERMES_AUTH_PATH")
    if override:
        return Path(override).expanduser()
    home = os.environ.get("HERMES_REAL_HOME") or os.environ.get("HOME")
    base = Path(home).expanduser() if home else Path.home()
    return base / ".hermes" / "auth.json"


def _rfc3339_z() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _valid_token_pair(access: Any, refresh: Any) -> dict | None:
    """A complete (access, refresh) pair or None. Never raises."""
    if not (isinstance(access, str) and access.strip()):
        return None
    if not (isinstance(refresh, str) and refresh.strip()):
        return None
    return {"access_token": access.strip(), "refresh_token": refresh.strip()}


def _pool_recency_key(item: dict) -> tuple:
    """Ordering key for credential_pool entries: newest timestamp wins.

    Falls back to id/label so the comparison is always well-typed.
    """
    for field in ("last_refresh", "refresh_at", "updated_at", "created_at", "added_at"):
        val = item.get(field)
        if isinstance(val, str) and val.strip():
            return (2, val.strip())
    return (1, str(item.get("id") or item.get("label") or ""))


class CodexOAuthHolder:
    """Single-flight reader/refresher over ``~/.hermes/auth.json``.

    Exactly ONE writer refreshes; concurrent callers block on the file lock and
    then observe the fresh token (double-checked, exactly as
    ``resolve_codex_runtime_credentials`` does at auth.py:4126-4139).

    The lock file is the same ``auth.json.lock`` sibling Hermes uses
    (``_auth_lock_path``), so a Hermes process and the proxy cannot refresh
    concurrently either.
    """

    def __init__(self, auth_path: str | os.PathLike | None = None,
                 lock_timeout_seconds: float = 30.0):
        self.auth_path = Path(auth_path).expanduser() if auth_path else _default_auth_path()
        self.lock_path = self.auth_path.with_name(self.auth_path.name + ".lock")
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        # In-process guard: flock is (per POSIX) per open-file-description, so a
        # second *thread* in the same process opening its own fd would not be
        # excluded by flock on some platforms. The threading lock removes that
        # ambiguity; the flock removes the cross-process one.
        self._thread_lock = threading.RLock()
        self._local = threading.local()

    # -- lock plumbing ------------------------------------------------------

    def _flock_depth(self) -> int:
        return int(getattr(self._local, "depth", 0))

    def _acquire(self, timeout_seconds: float) -> int:
        """Take an exclusive flock on the sibling lock file; return the fd."""
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        deadline = time.time() + max(0.0, float(timeout_seconds))
        try:
            fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise CodexAuthUnavailable(
                f"cannot open auth lock {self.lock_path}: {exc}", code="codex_lock_failed"
            ) from exc
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    os.close(fd)
                    raise CodexAuthUnavailable(
                        f"flock on {self.lock_path} failed: {exc}", code="codex_lock_failed"
                    ) from exc
                if time.time() >= deadline:
                    os.close(fd)
                    raise CodexAuthUnavailable(
                        f"timed out after {timeout_seconds:.1f}s waiting for the Codex "
                        f"OAuth lock {self.lock_path} — another process is refreshing",
                        code="codex_lock_timeout",
                    )
                time.sleep(0.05)

    @staticmethod
    def _release(fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            os.close(fd)
        except Exception:
            pass

    # -- token store --------------------------------------------------------

    def read_tokens_unlocked(self) -> dict | None:
        """A complete Codex token pair from the auth store, or None.

        Prefers the ``providers["openai-codex"]["tokens"]`` singleton; falls
        back to the newest valid ``credential_pool["openai-codex"]`` entry.
        Current Hermes (``hermes auth add``, 2026.8.x) writes ONLY the pool
        entry (inline ``access_token``/``refresh_token``), while this holder was
        written against the older singleton shape, so without the fallback the
        lane reports ``codex_auth_missing`` despite a valid credential on disk.
        ``_write_tokens`` already keeps both representations in sync. Never raises.
        """
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None

        # Collect the pair from BOTH shapes and pick the NEWEST by timestamp, so
        # a fresh `hermes auth add` (pool-only write) is never shadowed by a
        # stale singleton. The singleton is authoritative on a tie or when it
        # carries no timestamp (key rank 2), matching this holder's own writes.
        best_pair: dict | None = None
        best_key: tuple | None = None

        # 1) singleton shape (older Hermes / this holder's own writes)
        providers = data.get("providers")
        if isinstance(providers, dict):
            entry = providers.get("openai-codex")
            if isinstance(entry, dict):
                tokens = entry.get("tokens")
                if isinstance(tokens, dict):
                    pair = _valid_token_pair(
                        tokens.get("access_token"), tokens.get("refresh_token"))
                    if pair is not None:
                        key = _pool_recency_key(entry)
                        best_pair, best_key = pair, (2, "") if key[0] == 1 else key

        # 2) credential_pool (current Hermes layout)
        pool = data.get("credential_pool")
        if isinstance(pool, dict):
            entries = pool.get("openai-codex")
            if isinstance(entries, list):
                for item in entries:
                    if not isinstance(item, dict):
                        continue
                    pair = _valid_token_pair(
                        item.get("access_token"), item.get("refresh_token"))
                    if pair is None:
                        continue
                    key = _pool_recency_key(item)
                    if best_key is None or key > best_key:
                        best_pair, best_key = pair, key
        return best_pair

    def is_configured(self) -> bool:
        """True when a complete Codex credential pair is on disk (no network)."""
        return self.read_tokens_unlocked() is not None

    def _write_tokens(self, tokens: dict, *, previous_access: str | None) -> None:
        """Persist refreshed tokens atomically, preserving the rest of the file."""
        try:
            data = json.loads(self.auth_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        data.setdefault("version", 1)
        providers = data.setdefault("providers", {})
        if not isinstance(providers, dict):
            providers = data["providers"] = {}
        entry = providers.setdefault("openai-codex", {})
        if not isinstance(entry, dict):
            entry = providers["openai-codex"] = {}
        entry["tokens"] = {
            "access_token": tokens["access_token"],
            "refresh_token": tokens["refresh_token"],
        }
        if codex_account_id(tokens["access_token"]):
            entry.setdefault("account_id", codex_account_id(tokens["access_token"]))
        entry["last_refresh"] = _rfc3339_z()
        entry.setdefault("auth_mode", "chatgpt")

        # Keep the credential pool consistent with the singleton, mirroring
        # _sync_codex_pool_entries (auth.py:3655-3753): update the device_code
        # entry always; update a manual:device_code entry only when it holds the
        # token we just replaced (otherwise it is an independently-added
        # account and must not be clobbered, #39236).
        pool = data.get("credential_pool")
        if isinstance(pool, dict) and isinstance(pool.get("openai-codex"), list):
            for item in pool["openai-codex"]:
                if not isinstance(item, dict):
                    continue
                source = item.get("source")
                same = (
                    previous_access is not None
                    and item.get("access_token") == previous_access
                )
                if source == "device_code" or (source == "manual:device_code" and same):
                    item["access_token"] = tokens["access_token"]
                    item["refresh_token"] = tokens["refresh_token"]
                    item["last_refresh"] = _rfc3339_z()
                    item["last_status"] = None
                    item["last_error_code"] = None

        data["updated_at"] = _rfc3339_z()
        tmp = self.auth_path.with_name(self.auth_path.name + ".tmp")
        payload = json.dumps(data, indent=2, sort_keys=False)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(str(tmp), str(self.auth_path))
        except Exception:
            try:
                os.unlink(str(tmp))
            except Exception:
                pass
            raise

    # -- refresh ------------------------------------------------------------

    def refresh(self, refresh_token: str, timeout_seconds: float = 30.0) -> dict:
        """Exchange the refresh token. Returns the FULL new token pair.

        The codex token endpoint ROTATES the refresh token; the server-returned
        ``refresh_token`` replaces the stored one when present, and the old one
        is retained when the response omits it (auth.py:3928-3930).
        """
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": CODEX_OAUTH_CLIENT_ID,
        }).encode()
        req = urllib.request.Request(
            CODEX_OAUTH_TOKEN_URL,
            data=form,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": CODEX_OAUTH_USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as he:
            body = ""
            try:
                body = he.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            err_code = ""
            try:
                err_code = str((json.loads(body) or {}).get("error") or "")
            except Exception:
                pass
            if he.code == 429:
                raise CodexAuthUnavailable(
                    "codex token endpoint returned 429 (rate limited); the stored "
                    "refresh token is still valid — retry later",
                    code="codex_rate_limited", relogin_required=False, retryable=True,
                ) from he
            if err_code == "refresh_token_reused":
                raise CodexAuthUnavailable(
                    "codex refresh_token_reused — another client (Codex CLI / another "
                    "Hermes profile) consumed this refresh token; re-login required",
                    code="refresh_token_reused", relogin_required=True, retryable=False,
                ) from he
            if he.code in (401, 403) or err_code in ("invalid_grant", "invalid_token", "invalid_request"):
                raise CodexAuthUnavailable(
                    f"codex refresh rejected (HTTP {he.code} {err_code or ''})".strip(),
                    code=err_code or "codex_refresh_failed",
                    relogin_required=True, retryable=False,
                ) from he
            raise CodexAuthUnavailable(
                f"codex refresh failed: HTTP {he.code} {err_code or body}".strip(),
                code="codex_refresh_failed",
                relogin_required=he.code in (401, 403), retryable=True,
            ) from he
        except Exception as exc:
            raise CodexAuthUnavailable(
                f"codex token endpoint unreachable: {type(exc).__name__}: {exc}",
                code="codex_refresh_unreachable", retryable=True,
            ) from exc

        try:
            payload = json.loads(raw)
        except Exception as exc:
            raise CodexAuthUnavailable(
                "codex token endpoint returned a non-JSON body",
                code="codex_refresh_failed", retryable=True,
            ) from exc
        access = payload.get("access_token")
        if not (isinstance(access, str) and access.strip()):
            raise CodexAuthUnavailable(
                "codex token endpoint returned no access_token",
                code="codex_refresh_failed", retryable=True,
            )
        next_refresh = payload.get("refresh_token")
        if not (isinstance(next_refresh, str) and next_refresh.strip()):
            next_refresh = refresh_token  # not rotated — keep the old one
        return {"access_token": access.strip(), "refresh_token": next_refresh.strip()}

    # -- public API ---------------------------------------------------------

    def get_token(self, *, timeout_seconds: float | None = None) -> tuple[str, str | None]:
        """Return ``(access_token, account_id)``, refreshing single-flight.

        Fast path: an unexpired token is returned with no lock at all.
        Slow path: take the lock, RE-READ, and refresh only if still expiring.
        """
        hold = float(timeout_seconds if timeout_seconds is not None else self.lock_timeout_seconds)

        tokens = self.read_tokens_unlocked()
        if tokens and not jwt_is_expiring(tokens["access_token"]):
            return tokens["access_token"], codex_account_id(tokens["access_token"])

        with self._thread_lock:
            depth = self._flock_depth()
            fd = None
            if depth == 0:
                fd = self._acquire(hold)
            self._local.depth = depth + 1
            try:
                # Double-check UNDER the lock: a concurrent refresher (this
                # process or another) may have just replaced the token.
                tokens = self.read_tokens_unlocked()
                if tokens and not jwt_is_expiring(tokens["access_token"]):
                    return tokens["access_token"], codex_account_id(tokens["access_token"])
                if not tokens:
                    raise CodexAuthUnavailable(
                        f"no openai-codex OAuth credential in {self.auth_path} — run "
                        f"`hermes auth add openai-codex --type oauth`",
                        code="codex_auth_missing", relogin_required=True, retryable=False,
                    )
                previous_access = tokens["access_token"]
                fresh = self.refresh(tokens["refresh_token"], timeout_seconds=hold)
                self._write_tokens(fresh, previous_access=previous_access)
                return fresh["access_token"], codex_account_id(fresh["access_token"])
            finally:
                self._local.depth = depth
                if fd is not None:
                    self._release(fd)


    def force_refresh(self, *, timeout_seconds: float | None = None) -> dict:
        """Refresh the token unconditionally, under the same single-flight lock.

        Needed because a token can be invalidated server-side (401
        ``token_invalidated``) while its JWT ``exp`` is still in the future, so
        the fast path in :meth:`get_token` would keep returning a dead token.
        Callers that hit a 401 call this once and retry.
        """
        hold = float(timeout_seconds if timeout_seconds is not None
                     else self.lock_timeout_seconds)
        with self._thread_lock:
            depth = self._flock_depth()
            fd = None
            if depth == 0:
                fd = self._acquire(hold)
            self._local.depth = depth + 1
            try:
                tokens = self.read_tokens_unlocked()
                if not tokens:
                    raise CodexAuthUnavailable(
                        f"no openai-codex OAuth credential in {self.auth_path} — run "
                        f"`hermes auth add openai-codex --type oauth`",
                        code="codex_auth_missing", relogin_required=True, retryable=False)
                fresh = self.refresh(tokens["refresh_token"], timeout_seconds=hold)
                self._write_tokens(fresh, previous_access=tokens["access_token"])
                return fresh
            finally:
                self._local.depth = depth
                if fd is not None:
                    self._release(fd)


_default_holder: CodexOAuthHolder | None = None
_default_holder_lock = threading.Lock()


def default_holder() -> CodexOAuthHolder:
    """Process-wide holder (one lock file, one cached instance)."""
    global _default_holder
    if _default_holder is None:
        with _default_holder_lock:
            if _default_holder is None:
                _default_holder = CodexOAuthHolder()
    return _default_holder


# ── HTTP headers ────────────────────────────────────────────────────────────

def codex_headers(access_token: str, account_id: str | None = None,
                  session_id: str | None = None,
                  client_request_id: str | None = None) -> dict:
    """Headers for ``POST {base}/responses``.

    The first two are LOAD-BEARING and non-negotiable: Cloudflare in front of
    ``chatgpt.com/backend-api/codex`` whitelists a small set of first-party
    originators (``codex_cli_rs``, ``codex_vscode``, ``codex_sdk_ts``, anything
    starting with ``Codex``) and answers a non-residential IP (VPS) without one
    a bare **403 with ``cf-mitigated: challenge`` regardless of auth
    correctness** — a failure that is indistinguishable from a bad token
    (agent/auxiliary_client.py:1191-1227).
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "codex_cli_rs/0.0.0 (Hermes Agent)",
        "originator": "codex_cli_rs",
    }
    if isinstance(account_id, str) and account_id.strip():
        headings = {"ChatGPT-Account-ID": account_id.strip()}
        headers.update(headings)
    if isinstance(session_id, str) and session_id.strip():
        headers["session_id"] = session_id.strip()
    if isinstance(client_request_id, str) and client_request_id.strip():
        headers["x-client-request-id"] = client_request_id.strip()
    return headers


# ── tool schemas ────────────────────────────────────────────────────────────

def _bounded_prompt_cache_key(seed: str) -> str:
    """``pck_<sha256[:24]>`` — always within the 64-char backend cap."""
    digest = hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()[:24]
    return f"pck_{digest}"


def sanitize_codex_tool_schemas(tools: list[dict]) -> list[dict]:
    """Sanitise OpenAI tool schemas for the Codex backend's strict validator.

    Delegates to the vendored ``tool_schema_sanitizer`` (a copy of
    ``~/.hermes/hermes-agent/tools/schema_sanitizer.py``). The proxy cannot
    import the Hermes tree — the deployed ``~/.hermes/bot`` layout has no
    ``agent``/``tools`` package on ``sys.path``, and the lane deploys to hosts
    that may not carry a Hermes install at all — so the module is vendored
    rather than imported. If the vendored module is missing the schemas are
    passed through UNCHANGED (a stricter validator may then 400; that is a
    visible failure, never silent corruption).
    """
    if not tools:
        return tools
    try:
        import tool_schema_sanitizer as _tss  # type: ignore
    except Exception:
        return tools
    try:
        return _tss.sanitize_tool_schemas(tools)
    except Exception:
        return tools


# ── request translation: chat.completions -> Responses ──────────────────────

def _content_parts(content: Any, role: str) -> list[dict]:
    """Chat ``content`` (str or list) -> Responses content parts."""
    text_type = "output_text" if role == "assistant" else "input_text"
    if isinstance(content, str):
        return [{"type": text_type, "text": content}] if content else []
    if not isinstance(content, list):
        return [{"type": text_type, "text": str(content)}] if content is not None else []
    parts: list[dict] = []
    for part in content:
        if isinstance(part, str):
            if part:
                parts.append({"type": text_type, "text": part})
            continue
        if not isinstance(part, dict):
            continue
        ptype = str(part.get("type") or "").strip().lower()
        if ptype in ("text", "input_text", "output_text"):
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append({"type": text_type, "text": text})
            continue
        if ptype in ("image_url", "input_image"):
            ref = part.get("image_url")
            detail = part.get("detail")
            if isinstance(ref, dict):
                url = ref.get("url")
                detail = ref.get("detail", detail)
            else:
                url = ref
            if not isinstance(url, str) or not url:
                continue
            image_part: dict = {"type": "input_image", "image_url": url}
            if isinstance(detail, str) and detail.strip():
                image_part["detail"] = detail.strip()
            parts.append(image_part)
    return parts


def _content_text(content: Any) -> str:
    """Flatten chat content to plain text (system-prompt extraction)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        bits = []
        for part in content:
            if isinstance(part, str):
                bits.append(part)
            elif isinstance(part, dict):
                ptype = str(part.get("type") or "").strip().lower()
                if ptype in ("text", "input_text", "output_text"):
                    text = part.get("text")
                    if isinstance(text, str):
                        bits.append(text)
        return "\n".join(b for b in bits if b)
    return str(content)


def messages_to_responses_input(messages: Iterable[dict]) -> tuple[str | None, list[dict]]:
    """Split chat messages into ``(instructions, input_items)``.

    ``system``/``developer`` messages become ``instructions`` (the Responses
    API has no system role); everything else becomes an ``input`` item. A
    ``role="tool"`` message MUST become a ``function_call_output`` item — the
    private conversion loop this replaced let ``role="tool"`` leak into
    ``input[]`` and 400 the request (#5709). Assistant ``tool_calls`` become
    ``function_call`` items.
    """
    instructions_bits: list[str] = []
    items: list[dict] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role in ("system", "developer"):
            text = _content_text(msg.get("content"))
            if text.strip():
                instructions_bits.append(text)
            continue
        if role == "user":
            parts = _content_parts(msg.get("content"), "user")
            if parts:
                items.append({"role": "user", "content": parts})
            continue
        if role == "assistant":
            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") or {}
                    name = fn.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    call_id = call.get("id") or call.get("call_id")
                    item: dict = {
                        "type": "function_call",
                        "name": name,
                        "arguments": fn.get("arguments") or "{}",
                    }
                    if isinstance(call_id, str) and call_id.strip():
                        item["call_id"] = call_id.strip()[:_MAX_ITEM_ID_LEN]
                    items.append(item)
            parts = _content_parts(msg.get("content"), "assistant")
            if parts:
                items.append({"role": "assistant", "content": parts})
            continue
        if role == "tool":
            call_id = msg.get("tool_call_id") or msg.get("id")
            output = msg.get("content")
            if not isinstance(call_id, str) or not call_id.strip():
                # Without a call_id the backend cannot bind the output; sending
                # it would 400 the whole request. Drop it instead.
                continue
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False) if output is not None else ""
            items.append({
                "type": "function_call_output",
                "call_id": call_id.strip()[:_MAX_ITEM_ID_LEN],
                "output": output,
            })
            continue
        # Any other role (e.g. "function", "name") is not representable.

    instructions = "\n\n".join(b for b in instructions_bits if b.strip()) or None
    return instructions, items


def _responses_tools(tools: Any) -> list[dict] | None:
    """Chat tool schemas -> Responses function tools, sanitised for Codex."""
    if not isinstance(tools, list) or not tools:
        return None
    converted: list[dict] = []
    for item in tools:
        fn = item.get("function") if isinstance(item, dict) else None
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        converted.append({
            "type": "function",
            "name": name,
            "description": fn.get("description") or "",
            "strict": False,
            "parameters": params,
        })
    if not converted:
        return None
    sanitized = sanitize_codex_tool_schemas(
        [{"type": "function", "function": {
            "name": t["name"],
            "description": t["description"],
            "parameters": t["parameters"],
        }} for t in converted]
    )
    # Re-attach the sanitised parameter schemas onto the Responses shapes.
    for tool, clean in zip(converted, sanitized or []):
        fn = clean.get("function") if isinstance(clean, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("parameters"), dict):
            tool["parameters"] = fn["parameters"]
    return converted


def chat_request_to_responses(chat_body: dict, native_model: str,
                              *, stream: bool | None = None) -> dict:
    """Translate an OpenAI chat.completions request into a Responses request.

    Faithful to ``agent/transports/codex.build_kwargs`` (the authority):
    messages -> ``input``, system -> ``instructions``, ``store`` forced FALSE,
    ``tools`` omitted entirely when empty (the SDK crash in §2 of the T1 spec),
    ``max_output_tokens`` NOT sent on this backend, and no chat-only fields
    carried across.
    """
    if not isinstance(chat_body, dict):
        raise CodexRequestError("request body is not a JSON object")
    if not isinstance(native_model, str) or not native_model.strip():
        raise CodexRequestError("no model resolved for the codex lane")
    native_model = native_model.strip()

    instructions, input_items = messages_to_responses_input(chat_body.get("messages") or [])
    if not input_items:
        raise CodexRequestError("request has no representable input items")

    is_stream = bool(chat_body.get("stream")) if stream is None else bool(stream)

    payload: dict = {
        "model": native_model,
        "input": input_items,
        "store": False,
    }
    if instructions:
        payload["instructions"] = instructions
    tools = _responses_tools(chat_body.get("tools"))
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = chat_body.get("tool_choice") or "auto"
        payload["parallel_tool_calls"] = True
    if is_stream:
        payload["stream"] = True

    # A stable per-conversation cache key lifts prefix-cache hits without the
    # chat API's absent `user` field. Hashed, so it is always within the cap.
    seed = json.dumps(
        {
            "i": (instructions or "")[:2048],
            "t": [t.get("name") for t in (tools or [])],
            "m": input_items[0] if input_items else None,
        },
        sort_keys=True, ensure_ascii=False,
    )
    payload["prompt_cache_key"] = _bounded_prompt_cache_key(seed)[:_MAX_PROMPT_CACHE_KEY_LEN]

    # Explicitly NOT forwarded (chat-only): n, logprobs, top_logprobs, seed,
    # response_format, presence_penalty, frequency_penalty, logit_bias, user,
    # max_tokens (the codex backend 400s on max_output_tokens), stream_options.
    return payload


# ── response translation: Responses -> chat.completions ─────────────────────

def usage_from_responses(usage: Any) -> dict:
    """Responses ``usage`` -> OpenAI chat ``usage`` (for cost + Kalman)."""
    if not isinstance(usage, dict):
        return {}
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    out: dict = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    details = usage.get("input_tokens_details")
    cached = 0
    if isinstance(details, dict):
        try:
            cached = int(details.get("cached_tokens") or 0)
        except Exception:
            cached = 0
    reasoning = 0
    odetails = usage.get("output_tokens_details")
    if isinstance(odetails, dict):
        try:
            reasoning = int(odetails.get("reasoning_tokens") or 0)
        except Exception:
            reasoning = 0
    if cached or reasoning:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
        if reasoning:
            out["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return out


def _extract_output_text(resp: dict) -> str:
    """Final assistant text from a Responses object."""
    direct = resp.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct
    parts: list[str] = []
    for item in resp.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("output_text", "text") and isinstance(part.get("text"), str):
                parts.append(part["text"])
    return "".join(parts)


def _extract_tool_calls(resp: dict) -> list[dict]:
    """``function_call`` output items -> OpenAI ``tool_calls`` entries."""
    calls: list[dict] = []
    for item in resp.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        call_id = item.get("call_id") or item.get("id") or ""
        calls.append({
            "id": str(call_id),
            "type": "function",
            "function": {
                "name": name,
                "arguments": item.get("arguments") or "",
            },
        })
    return calls


def responses_to_chat_completion(resp: dict, model: str) -> dict:
    """Translate a Responses object into an OpenAI chat.completion object."""
    if not isinstance(resp, dict):
        raise CodexRequestError("upstream response is not a JSON object")
    status = resp.get("status")
    if status == "failed":
        err = (resp.get("error") or {}).get("message") if isinstance(resp.get("error"), dict) else None
        raise CodexRequestError(err or "codex response failed")
    text = _extract_output_text(resp)
    tool_calls = _extract_tool_calls(resp)
    if not text and not tool_calls:
        # A 200 with no content and no tool calls: soft miss, let the candidate
        # walk continue (matches _is_empty_completion's contract).
        raise CodexRequestError("codex response carried no output")

    finish = "tool_calls" if tool_calls else "stop"
    if status == "incomplete":
        details = resp.get("incomplete_details") or {}
        finish = "length" if details.get("reason") == "max_output_tokens" else "stop"

    message: dict = {"role": "assistant", "content": text or None}
    if tool_calls:
        message["tool_calls"] = tool_calls

    created = resp.get("created_at")
    if not isinstance(created, (int, float)):
        created = int(time.time())

    out: dict = {
        "id": resp.get("id") or f"chatcmpl-codex-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(created),
        "model": resp.get("model") or model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
    }
    usage = usage_from_responses(resp.get("usage"))
    if usage:
        out["usage"] = usage
    return out


# ── SSE translation: Codex events -> chat.completion.chunk ──────────────────

def collect_responses_from_sse(raw: bytes) -> dict:
    """Fold a Codex Responses SSE stream into the terminal response object.

    The backend is streaming-only, so a non-stream client is served by
    aggregating here and then calling :func:`responses_to_chat_completion`.
    Prefers the ``response.completed`` event (which carries ``output`` +
    ``usage``); falls back to assembling ``response.output_text.delta`` /
    ``response.output_item.done`` if the terminal frame's ``output`` is empty
    (observed 2026-10-06 for newer Codex slugs such as gpt-6-luna and
    gpt-6-astra). Raises CodexRequestError otherwise.
    """
    completed: dict | None = None
    text_parts: list[str] = []
    done_items: list[dict] = []
    for line in (raw or b"").splitlines():
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        try:
            ev = json.loads(line[5:].strip())
        except Exception:                                      # noqa: BLE001
            continue
        etype = ev.get("type")
        if etype == "response.completed":
            resp = ev.get("response")
            if isinstance(resp, dict):
                completed = resp
        elif etype == "response.incomplete":
            resp = ev.get("response")
            if isinstance(resp, dict):
                completed = resp
        elif etype == "response.output_text.delta":
            delta = ev.get("delta")
            if isinstance(delta, str):
                text_parts.append(delta)
        elif etype == "response.output_item.done":
            item = ev.get("item")
            if isinstance(item, dict):
                done_items.append(item)
        elif etype in ("error", "response.failed"):
            msg = ev.get("message") or (ev.get("response") or {}).get("error")
            raise CodexRequestError(f"codex stream error: {msg or etype}")

    if completed is None and done_items:
        completed = {"status": "completed", "output": done_items}

    if completed is not None:
        output = completed.get("output") or []
        existing_ids = {str(it.get("id")): True for it in output if isinstance(it, dict) and it.get("id")}
        for item in done_items:
            if isinstance(item, dict) and str(item.get("id")) not in existing_ids:
                output.append(item)
        if not output and text_parts:
            output = [{"type": "message", "role": "assistant",
                       "content": [{"type": "output_text", "text": "".join(text_parts)}]}]
        if output:
            completed["output"] = output
        return completed

    if text_parts:
        return {
            "status": "completed",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "".join(text_parts)}]}],
        }
    raise CodexRequestError("responses stream produced no completable output")


def _sse(payload: Any) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


class CodexStreamTranslator:
    """Translate the Codex Responses SSE stream into chat completion chunks.

    Event names come from ``agent/codex_runtime._consume_codex_event_stream``
    (the authority). Terminal events are ``response.completed`` /
    ``response.incomplete`` / ``response.failed``; ``error`` carries the real
    failure reason. ``response.completed`` is where ``response.usage`` lives —
    that is what the proxy's cost extraction reads back out of the buffered
    chat SSE (``_parse_usage``), so the final chunk MUST carry ``usage``.
    """

    def __init__(self, model: str, completion_id: str | None = None,
                 created: int | None = None):
        self.model = model
        self.completion_id = completion_id or f"chatcmpl-codex-{int(time.time() * 1000)}"
        self.created = int(created if created is not None else time.time())
        self.usage: dict | None = None
        self.finish_reason: str | None = None
        self.terminal = False
        self.final_chunk_sent = False
        self.error: str | None = None
        self.emitted_any_content = False
        self._buf = b""
        self._tool_index: dict[str, int] = {}
        self._next_tool_index = 0
        self._had_tool_calls = False

    # -- chunk factory ------------------------------------------------------

    def _chunk(self, delta: dict, finish_reason: str | None = None,
               usage: dict | None = None) -> bytes:
        body: dict = {
            "id": self.completion_id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }],
        }
        if usage:
            body["usage"] = usage
        return _sse(body)

    # -- feed ---------------------------------------------------------------

    def feed_bytes(self, chunk: bytes) -> list[bytes]:
        """Buffer raw bytes and translate every COMPLETE ``data:`` event."""
        out: list[bytes] = []
        if not chunk:
            return out
        self._buf += chunk
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            try:
                event = json.loads(payload)
            except Exception:
                continue
            out.extend(self.feed_event(event))
        return out

    def feed_event(self, event: Any) -> list[bytes]:
        if self.terminal or not isinstance(event, dict):
            return []
        etype = str(event.get("type") or "")

        if etype == "error":
            err = event.get("error")
            msg = ""
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("code") or "")
            elif isinstance(err, str):
                msg = err
            self.error = msg or "codex stream error"
            self.terminal = True
            raise CodexRequestError(self.error)

        if etype in ("response.output_text.delta", "response.text.delta"):
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                self.emitted_any_content = True
                return [self._chunk({"content": delta})]
            return []

        if etype.endswith("reasoning_text.delta") or etype.endswith("reasoning_summary_text.delta"):
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                return [self._chunk({"reasoning_content": delta})]
            return []

        if etype == "response.output_item.added":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                return self._tool_call_opened(item)
            return []

        if etype == "response.function_call_arguments.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                key = str(event.get("item_id") or event.get("call_id") or "")
                idx = self._tool_index.get(key, 0)
                return [self._chunk({"tool_calls": [{
                    "index": idx, "function": {"arguments": delta},
                }]})]
            return []

        if etype == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "message":
                for part in item.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    text = part.get("text")
                    if part.get("type") in ("output_text", "text") and isinstance(text, str) and text:
                        self.emitted_any_content = True
                        return [self._chunk({"content": text})]
            return []

        if etype in ("response.completed", "response.incomplete", "response.failed"):
            response = event.get("response")
            response = response if isinstance(response, dict) else {}
            if etype == "response.failed":
                err = response.get("error")
                msg = err.get("message") if isinstance(err, dict) else None
                self.error = str(msg or "codex response failed")
                self.terminal = True
                raise CodexRequestError(self.error)
            self.usage = usage_from_responses(response.get("usage")) or None
            if etype == "response.incomplete":
                details = response.get("incomplete_details") or {}
                self.finish_reason = (
                    "length" if isinstance(details, dict)
                    and details.get("reason") == "max_output_tokens" else "stop"
                )
            else:
                self.finish_reason = "tool_calls" if self._had_tool_calls else "stop"
            # Backfill any text the terminal frame carries that never arrived as
            # a delta (defensive: the SDK's helper did exactly this).
            text = _extract_output_text(response)
            pre: list[bytes] = []
            if text and not self.emitted_any_content:
                self.emitted_any_content = True
                pre.append(self._chunk({"content": text}))
            self.terminal = True
            return pre
        return []

    def _tool_call_opened(self, item: dict) -> list[bytes]:
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            return []
        call_id = str(item.get("call_id") or item.get("id") or "")
        if call_id not in self._tool_index:
            self._tool_index[call_id] = self._next_tool_index
            self._next_tool_index += 1
        idx = self._tool_index[call_id]
        # Responses argument deltas identify the output item, not the call ID.
        # Both identities must resolve to the same Chat Completions tool index.
        if item.get("id"):
            self._tool_index[str(item["id"])] = idx
        self._had_tool_calls = True
        return [self._chunk({"tool_calls": [{
            "index": idx,
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": item.get("arguments") or ""},
        }]})]

    def finalize(self) -> list[bytes]:
        """Emit the terminal chunk (carrying ``usage``) and ``[DONE]``.

        Idempotent. If the upstream stream ended without a terminal frame the
        finish reason is ``stop`` and no usage is attached — the caller can
        treat a stream with no content at all as a soft miss.
        """
        if self.final_chunk_sent:
            return []
        self.final_chunk_sent = True
        finish = self.finish_reason or ("tool_calls" if self._had_tool_calls else "stop")
        out = [self._chunk({}, finish_reason=finish, usage=self.usage)]
        out.append(b"data: [DONE]\n\n")
        return out


def iter_sse_events(lines: Iterable[bytes]) -> Iterator[dict]:
    """Yield decoded JSON events from an SSE byte-lines iterable (helper)."""
    for raw in lines:
        if not raw:
            continue
        line = raw.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            event = json.loads(payload)
        except Exception:
            continue
        if isinstance(event, dict):
            yield event
