"""User-owned, immutable backups of verified unified connections and model usage."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Annotated

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from ai_customer_service import AIServiceError, _bounded_text
from ai_provider_adapters import is_api_key_required, normalize_provider
from user_ai_connection import UserAIConnections, _guard, _integer, _json


_NAMESPACE = b"xianyu-saas:user-ai-profile:v1\0"
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS user_ai_profiles (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        id TEXT NOT NULL, name TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
        source_revision INTEGER NOT NULL, nonce BLOB NOT NULL, ciphertext BLOB NOT NULL,
        PRIMARY KEY(user_id, id), UNIQUE(user_id, name)
    )""",
    """CREATE TABLE IF NOT EXISTS user_ai_routing (
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        version INTEGER NOT NULL, connection_revision INTEGER NOT NULL,
        primary_id TEXT, secondary_id TEXT, CHECK (primary_id <> secondary_id)
    )""",
    """CREATE TABLE IF NOT EXISTS user_ai_usage (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        provider TEXT NOT NULL, model TEXT NOT NULL,
        responses INTEGER NOT NULL, reported INTEGER NOT NULL, fallback_responses INTEGER NOT NULL,
        input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
        PRIMARY KEY(user_id, provider, model)
    )""",
)


class ModelProfiles:
    @_guard
    def __init__(self, connections: UserAIConnections):
        self.connections = connections
        self.db = connections.db
        with self.db._lock:
            for statement in _SCHEMA:
                self.db.con.execute(statement)

    def _policy(self, uid, revision):
        row = self.db.con.execute(
            "SELECT version, connection_revision, primary_id, secondary_id FROM user_ai_routing WHERE user_id=?",
            (uid,),
        ).fetchone()
        # A normal settings save or clear advances the connection revision. A
        # previous selection must never follow it, even if the model is reused.
        if not row or row[1] != revision:
            return (row[0] if row else 0), None, None
        return row[0], row[2], row[3]

    @_guard
    def read(self, user_id):
        uid = _integer(user_id, positive=True)
        with self.db._lock:
            current = self.connections.read(uid)
            version, primary, secondary = self._policy(uid, current["revision"])
            profiles = self.db.con.execute(
                "SELECT id, name, provider, model FROM user_ai_profiles WHERE user_id=? ORDER BY rowid DESC",
                (uid,),
            ).fetchall()
            rows = self.db.con.execute(
                "SELECT provider, model, responses, reported, fallback_responses, input_tokens, output_tokens, total_tokens "
                "FROM user_ai_usage WHERE user_id=? ORDER BY total_tokens DESC, provider, model", (uid,),
            ).fetchall()
        counters = ("responses", "reported", "fallback_responses", "input_tokens", "output_tokens", "total_tokens")
        models = [dict(zip(("provider", "model", *counters), row)) for row in rows]
        totals = {}
        for key in counters:
            known = [model[key] for model in models if model[key] is not None]
            totals[key] = sum(known) if known or not key.endswith("_tokens") else None
        return {
            "revision": current["revision"], "version": version,
            "verified": current["connection_status"] == "verified",
            "provider": current["provider"], "model": current["model"],
            "primary_id": primary, "secondary_id": secondary,
            "profiles": [dict(zip(("id", "name", "provider", "model"), row)) for row in profiles],
            "usage": {**totals, "models": models},
        }

    def _cipher(self):
        encryption, _ = self.connections._keys()
        return AESGCM(hmac.new(encryption, _NAMESPACE, hashlib.sha256).digest())

    def _backup(self, uid, name):
        name = _bounded_text(name, 48, required=True)
        if not name.isprintable():
            raise AIServiceError("invalid_payload", 400)
        if self.db.con.execute("SELECT 1 FROM user_ai_profiles WHERE user_id=? AND name=?", (uid, name)).fetchone():
            raise AIServiceError("profile_name_taken", 409, "已有同名方案，请换一个名称")
        # runtime rejects legacy, cleared and unverified connections. Even a
        # keyless Ollama backup authenticates the complete verified identity.
        current = self.connections.runtime(uid)
        profile_id = secrets.token_hex(16)
        metadata = (uid, profile_id, name, current["provider"], current["model"], current["revision"])
        nonce = secrets.token_bytes(12)
        secret = _json({key: current[key] for key in ("base_url", "api_key")})
        ciphertext = self._cipher().encrypt(nonce, secret, _NAMESPACE + _json(metadata))
        self.db.con.execute(
            "INSERT INTO user_ai_profiles(user_id,id,name,provider,model,source_revision,nonce,ciphertext) "
            "VALUES (?,?,?,?,?,?,?,?)", (*metadata, nonce, ciphertext),
        )
        return profile_id

    def _open(self, uid, profile_id):
        row = self.db.con.execute(
            "SELECT user_id,id,name,provider,model,source_revision,nonce,ciphertext FROM user_ai_profiles "
            "WHERE user_id=? AND id=?", (uid, profile_id),
        ).fetchone()
        if row is None:
            raise AIServiceError("profile_not_found", 404, "模型方案不存在或已删除")
        cipher = self._cipher()
        try:
            raw = cipher.decrypt(row[6], row[7], _NAMESPACE + _json(row[:6]))
            secret = json.loads(raw)
            provider = normalize_provider(row[3])
            return {"provider": provider, "model": _bounded_text(row[4], 200, required=True),
                    "base_url": self.connections.ai_service.normalize_base_url(secret["base_url"], provider),
                    "api_key": _bounded_text(secret["api_key"], 4096, required=is_api_key_required(provider))}
        except Exception:
            raise AIServiceError("credential_unavailable", 503, "方案凭据不可用，请重新备份") from None

    @_guard
    def change(self, user_id, action, *, expected_revision, expected_version, confirm, name=None, profile_id=None):
        uid = _integer(user_id, positive=True)
        if confirm is not True:
            raise AIServiceError("confirmation_required", 409, "请确认此操作影响本人全部店铺")
        with self.connections._transaction():
            current = self.connections.read(uid)
            revision = current["revision"]
            version, primary, secondary = self._policy(uid, revision)
            if revision != _integer(expected_revision) or version != _integer(expected_version):
                raise AIServiceError("revision_conflict", 409)
            if action == "backup":
                if primary is not None:
                    raise AIServiceError("profile_exists", 409, "当前连接已备份")
                primary = self._backup(uid, name)
            elif action == "primary":
                connection = self._open(uid, profile_id)
                saved = self.connections._verified_row(uid, current, connection)
                self.connections._write_locked(uid, current, saved)
                revision = saved["revision"]
                primary, secondary = profile_id, None
            elif action == "secondary":
                if profile_id is not None:
                    other = self._open(uid, profile_id)
                    active = self.connections.runtime(uid)
                    if profile_id == primary or all(active[key] == value for key, value in other.items()):
                        raise AIServiceError("same_model", 409, "备用方案不能与主连接相同")
                secondary = profile_id
            elif action == "delete":
                cursor = self.db.con.execute("DELETE FROM user_ai_profiles WHERE user_id=? AND id=?", (uid, profile_id))
                if cursor.rowcount != 1:
                    raise AIServiceError("profile_not_found", 404, "模型方案不存在或已删除")
                if primary == profile_id:
                    primary = None  # The separately encrypted unified connection remains active.
                if secondary == profile_id:
                    secondary = None
            else:
                raise AIServiceError("invalid_payload", 400)
            self.db.con.execute(
                "INSERT INTO user_ai_routing(user_id,version,connection_revision,primary_id,secondary_id) "
                "VALUES (?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET version=excluded.version, "
                "connection_revision=excluded.connection_revision, primary_id=excluded.primary_id, "
                "secondary_id=excluded.secondary_id", (uid, version + 1, revision, primary, secondary),
            )
        return {"ok": True, "revision": revision, "version": version + 1}

    @_guard
    def route(self, uid, revision):
        with self.db._lock:
            current = self.connections.read(uid)
            if current["revision"] != revision:
                raise AIServiceError("revision_conflict", 409)
            version, _, secondary = self._policy(uid, revision)
            return version, secondary

    @_guard
    def secondary(self, uid, revision, route):
        with self.db._lock:
            if not route[1] or self.route(uid, revision) != route:
                raise AIServiceError("revision_conflict", 409)
            return self._open(uid, route[1])

    @_guard
    def record(self, uid, provider, model, usage, *, fallback):
        # Aggregate only. No prompts, response bodies, URLs, keys or request IDs.
        counts = tuple(usage[key] for key in ("input_tokens", "output_tokens", "total_tokens"))
        with self.connections._transaction():
            self.connections._user_exists(uid)
            self.db.con.execute(
                """INSERT INTO user_ai_usage(user_id,provider,model,responses,reported,fallback_responses,
                    input_tokens,output_tokens,total_tokens) VALUES (?,?,?,1,?,?,?,?,?)
                ON CONFLICT(user_id,provider,model) DO UPDATE SET
                    responses=responses+1, reported=reported+excluded.reported,
                    fallback_responses=fallback_responses+excluded.fallback_responses,
                    input_tokens=coalesce(input_tokens+excluded.input_tokens,input_tokens,excluded.input_tokens),
                    output_tokens=coalesce(output_tokens+excluded.output_tokens,output_tokens,excluded.output_tokens),
                    total_tokens=coalesce(total_tokens+excluded.total_tokens,total_tokens,excluded.total_tokens)""",
                (uid, provider, model, int(any(n is not None for n in counts)), int(fallback), *counts),
            )


class _Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)
    expected_version: int = Field(ge=0)
    confirm: bool


class _Backup(_Edit):
    name: str = Field(min_length=1, max_length=48)


_ProfileId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class _Selection(_Edit):
    profile_id: _ProfileId


class _Secondary(_Edit):
    profile_id: _ProfileId | None


def router(ctx) -> APIRouter:
    profiles = ModelProfiles(ctx.ai_service.user_connections)
    ctx.ai_service.model_profiles = profiles
    api = APIRouter(prefix="/api/settings/ai/model-profiles")

    def owner(user=Depends(ctx.Auth.current_user)):
        ctx._require_permission(user, "automation.ai")
        return int(user["id"])

    @api.get("")
    def settings(uid=Depends(owner)):
        try:
            return profiles.read(uid)
        except AIServiceError as exc:
            ctx._raise_ai_error(exc)

    def change(uid, request, action, body):
        try:
            result = profiles.change(uid, action, **body.model_dump())
        except AIServiceError as exc:
            ctx._raise_ai_error(exc)
        ctx._audit("ai.connection_changed", request, actor_user_id=uid, target_type="user", target_id=str(uid),
                   metadata={"status": "profile_" + action, "version": str(result["revision"])})
        return result

    @api.post("")
    def backup(body: _Backup, request: Request, uid=Depends(owner)):
        return change(uid, request, "backup", body)

    @api.put("/primary")
    def primary(body: _Selection, request: Request, uid=Depends(owner)):
        return change(uid, request, "primary", body)

    @api.put("/secondary")
    def secondary(body: _Secondary, request: Request, uid=Depends(owner)):
        return change(uid, request, "secondary", body)

    @api.delete("")
    def delete(body: _Selection, request: Request, uid=Depends(owner)):
        return change(uid, request, "delete", body)

    return api
