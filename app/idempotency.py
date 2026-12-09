"""Request idempotency for financial mutations."""
import hashlib
import json

from fastapi import HTTPException


def request_hash(payload) -> str:
    body = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def begin(tx, user, endpoint: str, key: str | None, payload):
    if key is None:
        return None, None
    key = key.strip()
    if not key or len(key) > 128:
        raise HTTPException(422, "Idempotency-Key must contain 1 to 128 characters")
    tx.run("DELETE FROM api_idempotency_keys WHERE expires_at < now()")
    digest = request_hash(payload)
    inserted = tx.one(
        """INSERT INTO api_idempotency_keys(management_id,user_id,endpoint,idempotency_key,request_hash)
           VALUES(%s,%s,%s,%s,%s) ON CONFLICT (management_id,user_id,endpoint,idempotency_key) DO NOTHING RETURNING id""",
        (user["management"], user["id"], endpoint, key, digest))
    if inserted:
        return None, inserted["id"]
    existing = tx.one(
        """SELECT id,request_hash,response FROM api_idempotency_keys
           WHERE management_id=%s AND user_id=%s AND endpoint=%s AND idempotency_key=%s FOR UPDATE""",
        (user["management"], user["id"], endpoint, key))
    if not existing:
        raise HTTPException(409, "Idempotency key expired; retry with a new key")
    if existing["request_hash"].strip() != digest:
        raise HTTPException(409, "Idempotency-Key was already used with a different request")
    if existing["response"] is None:
        raise HTTPException(409, "An identical request is still being processed")
    return existing["response"], None


def finish(tx, record_id, response):
    if record_id is not None:
        tx.run("UPDATE api_idempotency_keys SET response=%s::jsonb WHERE id=%s",
               (json.dumps(response, separators=(",", ":"), default=str), record_id))
