import os
import json
import time
import secrets
import string
import logging
from typing import Optional, Tuple
from icecream import ic

logger = logging.getLogger("shop.otp_manager")

REDIS_URL = os.getenv("PLATFORM_REDIS_URL") or "redis://127.0.0.1:6379"

# In-memory fallback dictionary: shop_id -> {"otp": str, "email": str, "expires_at": float}
_OTP_FALLBACK_STORE = {}

def generate_deletion_otp() -> str:
    """Generate a 6-digit cryptographically secure numeric OTP."""
    return f"{secrets.randbelow(900000) + 100000}"

async def _get_redis_client():
    try:
        import redis.asyncio as aioredis
        client = aioredis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=2)
        return client
    except Exception as e:
        logger.warning(f"Could not initialize Redis client: {e}")
        return None

async def store_deletion_otp(shop_id: str, otp: str, email: str, expiry_seconds: int = 600) -> bool:
    """
    Store the shop deletion OTP with 10-minute (600s) expiry.
    Uses Redis as primary and in-memory/MongoDB as fallback.
    """
    expires_at = time.time() + expiry_seconds
    data = {
        "otp": otp,
        "email": email,
        "shop_id": shop_id,
        "expires_at": expires_at,
        "created_at": time.time()
    }
    
    # 1. Fallback in-memory store
    _OTP_FALLBACK_STORE[shop_id] = data

    # 2. Redis store
    try:
        redis_client = await _get_redis_client()
        if redis_client:
            await redis_client.setex(
                f"shop_delete_otp:{shop_id}",
                expiry_seconds,
                json.dumps(data)
            )
            await redis_client.close()
            ic(f"Stored deletion OTP in Redis for shop {shop_id} (expires in {expiry_seconds}s)")
    except Exception as e:
        logger.warning(f"Failed to store deletion OTP in Redis (using fallback): {e}")

    # 3. Optional MongoDB backup
    try:
        from infras.read_db.main import MONGO_CLIENT
        db = MONGO_CLIENT["ShopEmployeeServiceDb"]
        await db["shop_deletion_otps"].update_one(
            {"shop_id": shop_id},
            {"$set": data},
            upsert=True
        )
    except Exception:
        pass

    return True

async def verify_deletion_otp(shop_id: str, submitted_otp: str) -> Tuple[bool, str]:
    """
    Validate the deletion OTP against stored code.
    If valid, immediately deletes/consumes the OTP to prevent replay.
    Returns (is_valid: bool, message: str).
    """
    if not submitted_otp or not submitted_otp.strip():
        return False, "OTP code is required."

    submitted_otp = submitted_otp.strip()
    now = time.time()
    stored_data = None

    # 1. Try Redis first
    try:
        redis_client = await _get_redis_client()
        if redis_client:
            val = await redis_client.get(f"shop_delete_otp:{shop_id}")
            if val:
                stored_data = json.loads(val)
    except Exception as e:
        logger.warning(f"Error checking Redis for deletion OTP: {e}")

    # 2. Check in-memory fallback if Redis was empty/unavailable
    if not stored_data and shop_id in _OTP_FALLBACK_STORE:
        fallback_item = _OTP_FALLBACK_STORE[shop_id]
        if fallback_item.get("expires_at", 0) > now:
            stored_data = fallback_item
        else:
            _OTP_FALLBACK_STORE.pop(shop_id, None)

    # 3. Check MongoDB backup if still not found
    if not stored_data:
        try:
            from infras.read_db.main import MONGO_CLIENT
            db = MONGO_CLIENT["ShopEmployeeServiceDb"]
            doc = await db["shop_deletion_otps"].find_one({"shop_id": shop_id})
            if doc and doc.get("expires_at", 0) > now:
                stored_data = doc
        except Exception:
            pass

    if not stored_data:
        return False, "Verification OTP has expired or was not requested. Please request a new code."

    if stored_data.get("expires_at", 0) <= now:
        # Expired
        await clear_deletion_otp(shop_id)
        return False, "Verification OTP has expired. Please request a new code."

    stored_code = str(stored_data.get("otp", "")).strip()
    if stored_code != submitted_otp:
        return False, "Invalid verification code. Please check your email and try again."

    # Code is valid! Consume/invalidate immediately
    await clear_deletion_otp(shop_id)
    return True, "Verification successful."

async def clear_deletion_otp(shop_id: str):
    """Purge OTP key from Redis, in-memory, and Mongo."""
    _OTP_FALLBACK_STORE.pop(shop_id, None)
    try:
        redis_client = await _get_redis_client()
        if redis_client:
            await redis_client.delete(f"shop_delete_otp:{shop_id}")
            await redis_client.close()
    except Exception:
        pass
    try:
        from infras.read_db.main import MONGO_CLIENT
        db = MONGO_CLIENT["ShopEmployeeServiceDb"]
        await db["shop_deletion_otps"].delete_many({"shop_id": shop_id})
    except Exception:
        pass
