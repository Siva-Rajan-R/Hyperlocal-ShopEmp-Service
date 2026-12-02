import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, urlunparse

import asyncpg
import jwt
from dotenv import dotenv_values
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select

from core.configs.settings_config import SETTINGS
from core.utils.auth_helper import ACCESS_TOKEN_SECRET
from infras.primary_db.main import AsyncSession, get_pg_async_session
from infras.primary_db.models.employee_model import Employees
from infras.primary_db.models.shop_model import (
    ShopAnnouncements,
    ShopDelivery,
    ShopFollowers,
    ShopOperatingHours,
    Shops,
)
from infras.primary_db.models.subscription_model import ShopSubscriptions, SubscriptionTransactions
from infras.primary_db.services.subscription_service import get_exempt_emails, _to_utc
from infras.read_db.main import MONGO_CLIENT

router = APIRouter(
    tags=["Platform Admin"],
    prefix="/shops/admin",
)


class AdminLoginSchema(BaseModel):
    email: str
    password: str


def _read_env_value(key: str) -> str:
    val = os.getenv(key, "")
    if val:
        return val
    env_path = Path(__file__).resolve().parents[3] / ".env"
    if env_path.exists():
        return dotenv_values(env_path).get(key, "") or ""
    return ""


def get_admin_users() -> Dict[str, str]:
    """
    Read configured admin email -> password mapping from ADMIN_USERS in env / .env.
    Supports either:
      - Comma-separated pairs: "a@x.com:Pass1,b@y.com:Pass2"
      - JSON object: '{"a@x.com": "Pass1"}'
    """
    raw = _read_env_value("ADMIN_USERS").strip()
    if not raw:
        return {}

    users: Dict[str, str] = {}
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    email = str(k).strip().lower()
                    pwd = str(v)
                    if email and pwd:
                        users[email] = pwd
                return users
        except Exception:
            pass

    for entry in raw.split(","):
        entry = entry.strip()
        if ":" not in entry:
            continue
        email_part, pwd_part = entry.split(":", 1)
        email = email_part.strip().lower()
        pwd = pwd_part.strip()
        if email and pwd:
            users[email] = pwd
    return users


def _create_admin_token(email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "email": email,
        "token_type": "admin",
        "iat": now,
        "exp": now + timedelta(hours=24),
    }
    return jwt.encode(payload, ACCESS_TOKEN_SECRET, algorithm="HS256")


async def require_admin(
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> Dict[str, Any]:
    """
    Strict backend-level admin guard:
    1. Requires Authorization: Bearer <admin_jwt> issued by /shops/admin/login.
    2. Verifies signature, expiry, token_type == 'admin', and email still exists in ADMIN_USERS.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Admin authentication required")

    token = authorization[7:].strip()
    try:
        payload = jwt.decode(token, ACCESS_TOKEN_SECRET, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Admin session expired. Please sign in again.")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid admin token")

    if payload.get("token_type") != "admin":
        raise HTTPException(status_code=401, detail="Invalid admin token type")

    email = str(payload.get("email") or "").strip().lower()
    admin_users = get_admin_users()
    if not email or email not in admin_users:
        raise HTTPException(
            status_code=403,
            detail="Access denied: Your email is not authorized for the Admin Portal.",
        )

    return {"email": email}


@router.post("/login")
async def admin_login(data: AdminLoginSchema) -> Dict[str, Any]:
    email = data.email.strip().lower()
    password = data.password
    admin_users = get_admin_users()

    if not admin_users:
        raise HTTPException(
            status_code=503,
            detail="Admin login is not configured on the server (missing ADMIN_USERS).",
        )

    expected_pwd = admin_users.get(email)
    if not expected_pwd or not hmac.compare_digest(password, expected_pwd):
        raise HTTPException(
            status_code=401,
            detail="Invalid admin email or password.",
        )

    token = _create_admin_token(email)
    return {
        "access_token": token,
        "token_type": "bearer",
        "email": email,
    }


@router.get("/me")
async def get_admin_me(admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    return {
        "authorized": True,
        "email": admin["email"],
    }


@router.get("/overview")
async def get_admin_overview(
    session: AsyncSession = Depends(get_pg_async_session),
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    cutoff_7d = now - timedelta(days=7)
    cutoff_30d = now - timedelta(days=30)
    exempt_emails = get_exempt_emails()
    admin_emails = set(get_admin_users().keys())

    # 1. Fetch all users from AuthenticationServiceDb.users
    users_col = MONGO_CLIENT["AuthenticationServiceDb"]["users"]
    raw_users = await users_col.find(
        {},
        {
            "_id": 0,
            "user_id": 1,
            "email": 1,
            "name": 1,
            "entity_name": 1,
            "mobilenumber": 1,
            "mobile": 1,
            "additional_infos": 1,
            "created_at": 1,
        },
    ).to_list(length=10000)

    # Detect ShopiQ customer accounts from DigitalStoreUserServiceDb & online orders
    shopiq_user_ids = set()
    try:
        ds_db = MONGO_CLIENT["DigitalStoreUserServiceDb"]
        for cname in await ds_db.list_collection_names():
            if cname.startswith("system."):
                continue
            docs = await ds_db[cname].find({}, {"_id": 0, "user_id": 1}).to_list(length=10000)
            for d in docs:
                if d.get("user_id"):
                    shopiq_user_ids.add(str(d["user_id"]))
    except Exception:
        pass

    try:
        online_uids = await MONGO_CLIENT["OrdersDb"]["OrdersCollection"].distinct(
            "online_details.user_id",
            {"origin": {"$in": ["ONLINE", "online", "DIGITAL_STORE", "SHOPIQ"]}},
        )
        for uid in online_uids:
            if uid:
                shopiq_user_ids.add(str(uid))
    except Exception:
        pass

    # Detect InventQ employee accounts from Postgres employees
    emp_user_ids = set()
    try:
        emp_rows = (await session.execute(select(Employees.user_id))).scalars().all()
        emp_user_ids = {str(u) for u in emp_rows if u}
    except Exception:
        pass

    user_by_id: Dict[str, Dict[str, Any]] = {}
    new_users_7d = 0
    new_users_30d = 0

    for u in raw_users:
        uid = str(u.get("user_id") or "")
        if not uid:
            continue
        email = str(u.get("email") or "").strip().lower()
        created_dt = _to_utc(u.get("created_at"))
        if created_dt:
            if created_dt >= cutoff_7d:
                new_users_7d += 1
            if created_dt >= cutoff_30d:
                new_users_30d += 1

        add_info = u.get("additional_infos") if isinstance(u.get("additional_infos"), dict) else {}
        svc_upper = str(add_info.get("service") or "").upper()
        client_lower = str(add_info.get("client_type") or "").lower()
        entity_lower = str(add_info.get("entity_type") or "").lower()
        is_app_flag = bool(add_info.get("is_app"))

        has_shopiq_signal = (
            is_app_flag
            or client_lower in ("app", "mobile")
            or entity_lower in ("app", "mobile")
            or svc_upper in ("HYPERLOCAL_APP", "DIGITAL_STORE", "SHOPIQ")
            or (uid in shopiq_user_ids)
        )
        has_inventq_signal = (
            svc_upper in ("HYPERLOCAL-INVENTORY", "HYPERLOCAL_INVENTORY", "INVENTQ")
            or client_lower == "web"
            or (uid in emp_user_ids)
            or (not has_shopiq_signal)
        )

        user_by_id[uid] = {
            "user_id": uid,
            "email": email,
            "name": u.get("entity_name") or u.get("name") or (email.split("@")[0] if email else "User"),
            "mobilenumber": u.get("mobilenumber") or u.get("mobile") or "",
            "created_at": created_dt.isoformat() if created_dt else None,
            "_created_dt": created_dt,
            "_has_shopiq": has_shopiq_signal,
            "_has_inventq": has_inventq_signal,
            "platform": "both" if (has_shopiq_signal and has_inventq_signal) else ("shopiq" if has_shopiq_signal else "inventq"),
            "shops_count": 0,
            "total_orders": 0,
            "total_sales_amount": 0.0,
            "is_admin": email in admin_emails,
            "is_exempt": email in exempt_emails,
        }

    # 2. Fetch all non-deleted shops & subscriptions from Postgres
    shops_res = await session.execute(
        select(Shops).where(Shops.is_deleted == False).order_by(Shops.created_at.desc())
    )
    shops_rows = shops_res.scalars().all()

    subs_res = await session.execute(select(ShopSubscriptions))
    subs_by_shop: Dict[str, ShopSubscriptions] = {
        s.shop_id: s for s in subs_res.scalars().all()
    }

    tx_res = await session.execute(
        select(SubscriptionTransactions).where(SubscriptionTransactions.status == "paid")
    )
    paid_tx_rows = tx_res.scalars().all()
    paid_revenue = sum(float(t.amount or 0) for t in paid_tx_rows)

    # 3. Aggregate orders & sales per shop from OrdersDb.OrdersCollection
    orders_col = MONGO_CLIENT["OrdersDb"]["OrdersCollection"]
    order_pipeline = [
        {
            "$match": {
                "type": {"$ne": "EXCHANGE"},
                "status": {"$nin": ["CANCELLED", "cancelled"]},
            }
        },
        {
            "$group": {
                "_id": "$shop_id",
                "total_orders": {"$sum": 1},
                "pos_orders": {
                    "$sum": {
                        "$cond": [
                            {"$in": [{"$toUpper": {"$ifNull": ["$origin", ""]}}, ["POS", "BILLING", "OFFLINE"]]},
                            1,
                            0,
                        ]
                    }
                },
                "online_orders": {
                    "$sum": {
                        "$cond": [
                            {"$in": [{"$toUpper": {"$ifNull": ["$origin", ""]}}, ["ONLINE", "DIGITAL_STORE", "WEB", "APP"]]},
                            1,
                            0,
                        ]
                    }
                },
                "total_sales_amount": {
                    "$sum": {
                        "$ifNull": [
                            "$total_sellprice",
                            {"$ifNull": ["$calculation_infos.total", {"$ifNull": ["$item_infos.total_order_amount", 0]}]},
                        ]
                    }
                },
                "last_order_at": {"$max": "$created_at"},
            }
        },
    ]
    order_stats_list = await orders_col.aggregate(order_pipeline).to_list(length=10000)
    orders_by_shop: Dict[str, Dict[str, Any]] = {
        str(row["_id"]): row for row in order_stats_list if row.get("_id")
    }

    shops_payload: List[Dict[str, Any]] = []
    total_orders_all = 0
    total_sales_all = 0.0
    paid_subscriptions_count = 0
    active_trials_count = 0
    expired_shops_count = 0

    for s in shops_rows:
        owner = user_by_id.get(s.user_id)
        owner_email = owner["email"] if owner else ""
        owner_name = owner["name"] if owner else ""
        is_exempt = owner_email in exempt_emails

        o_stat = orders_by_shop.get(s.id, {})
        shop_orders = int(o_stat.get("total_orders") or 0)
        shop_pos_orders = int(o_stat.get("pos_orders") or 0)
        shop_online_orders = int(o_stat.get("online_orders") or 0)
        shop_sales = round(float(o_stat.get("total_sales_amount") or 0.0), 2)
        last_order_dt = _to_utc(o_stat.get("last_order_at"))

        total_orders_all += shop_orders
        total_sales_all += shop_sales

        if owner:
            owner["shops_count"] += 1
            owner["total_orders"] += shop_orders
            owner["total_sales_amount"] = round(owner["total_sales_amount"] + shop_sales, 2)
            owner["_has_inventq"] = True
            owner["platform"] = "both" if owner["_has_shopiq"] else "inventq"

        sub = subs_by_shop.get(s.id)
        signup_anchor = (owner["_created_dt"] if owner and owner.get("_created_dt") else None) or _to_utc(s.created_at) or now
        trial_end = signup_anchor + timedelta(days=14)

        if is_exempt:
            sub_status = "exempt"
            plan_id = "pro"
        elif sub and sub.status == "active" and sub.current_period_end and _to_utc(sub.current_period_end) > now:
            sub_status = "active"
            plan_id = sub.plan_id
            paid_subscriptions_count += 1
        elif now <= trial_end:
            sub_status = "trialing"
            plan_id = sub.plan_id if sub else "basic"
            active_trials_count += 1
        else:
            sub_status = "expired"
            plan_id = sub.plan_id if sub else "basic"
            expired_shops_count += 1

        shops_payload.append(
            {
                "shop_id": s.id,
                "name": s.name,
                "owner_user_id": s.user_id,
                "owner_email": owner_email,
                "owner_name": owner_name,
                "categories": s.categories or [],
                "visible_online": bool(s.visible_online),
                "created_at": s.created_at.isoformat() if s.created_at else None,
                "total_orders": shop_orders,
                "pos_orders": shop_pos_orders,
                "online_orders": shop_online_orders,
                "total_sales_amount": shop_sales,
                "last_order_at": last_order_dt.isoformat() if last_order_dt else None,
                "subscription_status": sub_status,
                "plan_id": plan_id,
                "trial_ends_at": trial_end.isoformat(),
                "is_exempt": is_exempt,
            }
        )

    shops_payload.sort(key=lambda x: (x["total_sales_amount"], x["total_orders"]), reverse=True)

    users_payload: List[Dict[str, Any]] = []
    inventq_users_count = 0
    shopiq_users_count = 0
    both_users_count = 0
    for u in user_by_id.values():
        plat = u.get("platform", "inventq")
        if plat == "both":
            both_users_count += 1
        elif plat == "shopiq":
            shopiq_users_count += 1
        else:
            inventq_users_count += 1
        item = {k: v for k, v in u.items() if k not in ("_created_dt", "_has_shopiq", "_has_inventq")}
        users_payload.append(item)
    users_payload.sort(key=lambda x: x["created_at"] or "", reverse=True)

    return {
        "admin": admin,
        "summary": {
            "total_users": len(users_payload),
            "inventq_users": inventq_users_count,
            "shopiq_users": shopiq_users_count,
            "both_users": both_users_count,
            "new_users_7d": new_users_7d,
            "new_users_30d": new_users_30d,
            "total_shops": len(shops_payload),
            "online_shops": sum(1 for s in shops_payload if s["visible_online"]),
            "total_orders": total_orders_all,
            "total_sales_amount": round(total_sales_all, 2),
            "paid_subscriptions": paid_subscriptions_count,
            "active_trials": active_trials_count,
            "expired_shops": expired_shops_count,
            "subscription_revenue": round(paid_revenue, 2),
        },
        "shops": shops_payload,
        "users": users_payload,
    }


async def _hard_delete_pg_across_dbs(column_name: str, value: str) -> Dict[str, int]:
    """Delete rows matching column_name = value across all service Postgres databases."""
    deleted_counts: Dict[str, int] = {}
    raw_pg = str(SETTINGS.PG_DATABASE_URL or "")
    if not raw_pg:
        return deleted_counts

    asyncpg_base = raw_pg.replace("postgresql+asyncpg://", "postgresql://")
    parsed = urlparse(asyncpg_base)
    service_dbs = [
        "OrderServiceDb",
        "PurchaseServiceDb",
        "InventoryServiceDb",
        "StockMovAdjServiceDb",
        "CustomerServiceDb",
        "SupplierServiceDb",
        "ProductServiceDb",
        "UtilityServiceFieldsDb",
        "AccountServiceDb",
    ]

    for db_name in service_dbs:
        db_dsn = urlunparse(parsed._replace(path=f"/{db_name}"))
        conn = None
        try:
            conn = await asyncpg.connect(db_dsn, timeout=5)
            rows = await conn.fetch(
                """
                SELECT table_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND column_name = $1
                """,
                column_name,
            )
            pending = [r["table_name"] for r in rows]
            # Multi-pass delete so FK child tables are removed before parent tables
            for _ in range(len(pending) + 1):
                if not pending:
                    break
                next_pending = []
                progressed = False
                for tbl in pending:
                    try:
                        res = await conn.execute(f'DELETE FROM "{tbl}" WHERE "{column_name}" = $1', value)
                        cnt = int(res.split()[-1]) if res and res.split()[-1].isdigit() else 0
                        if cnt > 0:
                            deleted_counts[f"{db_name}.{tbl}"] = deleted_counts.get(f"{db_name}.{tbl}", 0) + cnt
                        progressed = True
                    except Exception:
                        next_pending.append(tbl)
                pending = next_pending
                if not progressed:
                    break
        except Exception:
            pass
        finally:
            if conn:
                try:
                    await conn.close()
                except Exception:
                    pass
    return deleted_counts


async def _hard_delete_mongo_by_field(field_queries: List[Dict[str, Any]], skip_auth_db: bool = True) -> int:
    """Delete matching documents across all non-system MongoDB databases."""
    total_deleted = 0
    try:
        db_names = await MONGO_CLIENT.list_database_names()
    except Exception:
        db_names = [
            "AnalyticsDb",
            "CustomerReadDb",
            "DigitalStoreUserServiceDb",
            "InventoryServiceReadDb",
            "NotificationServiceDb",
            "OrdersDb",
            "PurchaseServiceReadDb",
            "ShopEmpDb",
            "ShopEmpServiceDb",
            "ShopEmployeeServiceDb",
            "StockMovAdjServiceReadDb",
            "SupplierServiceReadDb",
            "UtilityServiceReadDb",
            "AuthenticationServiceDb",
        ]

    system_dbs = {"admin", "config", "local"}
    query = {"$or": field_queries} if len(field_queries) > 1 else field_queries[0]

    for db_name in db_names:
        if db_name in system_dbs:
            continue
        if skip_auth_db and db_name == "AuthenticationServiceDb":
            continue
        db = MONGO_CLIENT[db_name]
        try:
            coll_names = await db.list_collection_names()
        except Exception:
            continue
        for cname in coll_names:
            if cname.startswith("system."):
                continue
            try:
                res = await db[cname].delete_many(query)
                total_deleted += int(res.deleted_count or 0)
            except Exception:
                pass
    return total_deleted


async def _hard_delete_shop_internal(shop_id: str, session: AsyncSession) -> Dict[str, Any]:
    # 1. Delete from ShopEmployeeServiceDb (Postgres)
    await session.execute(delete(SubscriptionTransactions).where(SubscriptionTransactions.shop_id == shop_id))
    await session.execute(delete(ShopSubscriptions).where(ShopSubscriptions.shop_id == shop_id))
    await session.execute(delete(Employees).where(Employees.shop_id == shop_id))
    await session.execute(delete(ShopFollowers).where(ShopFollowers.shop_id == shop_id))
    await session.execute(delete(ShopOperatingHours).where(ShopOperatingHours.shop_id == shop_id))
    await session.execute(delete(ShopDelivery).where(ShopDelivery.shop_id == shop_id))
    await session.execute(delete(ShopAnnouncements).where(ShopAnnouncements.shop_id == shop_id))
    shop_res = await session.execute(delete(Shops).where(Shops.id == shop_id))
    await session.commit()

    # 2. Delete from all other service Postgres DBs
    pg_counts = await _hard_delete_pg_across_dbs("shop_id", shop_id)

    # 3. Delete from all MongoDB read/analytics DBs
    mongo_deleted = await _hard_delete_mongo_by_field(
        [{"shop_id": shop_id}, {"id": shop_id}],
        skip_auth_db=True,
    )

    return {
        "shop_id": shop_id,
        "pg_shop_deleted": int(shop_res.rowcount or 0),
        "pg_related_deleted": pg_counts,
        "mongo_deleted": mongo_deleted,
    }


@router.delete("/shops/{shop_id}")
async def delete_shop_permanently(
    shop_id: str,
    session: AsyncSession = Depends(get_pg_async_session),
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    shop_row = (await session.execute(select(Shops).where(Shops.id == shop_id))).scalar_one_or_none()
    if not shop_row:
        raise HTTPException(status_code=404, detail="Shop not found")

    details = await _hard_delete_shop_internal(shop_id, session)
    return {
        "success": True,
        "message": f"Shop '{shop_row.name}' permanently deleted from all databases.",
        "deleted_by": admin["email"],
        **details,
    }


@router.delete("/users/{user_id}")
async def delete_user_permanently(
    user_id: str,
    session: AsyncSession = Depends(get_pg_async_session),
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    auth_db = MONGO_CLIENT["AuthenticationServiceDb"]
    user_doc = await auth_db["users"].find_one({"user_id": user_id}, {"email": 1, "name": 1})
    user_email = str((user_doc or {}).get("email") or "").strip().lower()

    if user_email and user_email == admin["email"]:
        raise HTTPException(status_code=400, detail="Cannot delete your own currently signed-in admin account.")

    # 1. Hard-delete all shops owned by this user first
    owned_shops = (await session.execute(select(Shops.id).where(Shops.user_id == user_id))).scalars().all()
    deleted_shops = []
    for sid in owned_shops:
        deleted_shops.append(await _hard_delete_shop_internal(sid, session))

    # 2. Delete user-level records in ShopEmployeeServiceDb
    await session.execute(delete(SubscriptionTransactions).where(SubscriptionTransactions.user_id == user_id))
    await session.execute(delete(ShopSubscriptions).where(ShopSubscriptions.user_id == user_id))
    await session.execute(delete(Employees).where(Employees.user_id == user_id))
    await session.execute(delete(ShopFollowers).where(ShopFollowers.user_id == user_id))
    await session.commit()

    # 3. Delete user-level records across all other service Postgres DBs
    pg_counts = await _hard_delete_pg_across_dbs("user_id", user_id)

    # 4. Delete user & tokens from AuthenticationServiceDb and all other MongoDB DBs
    mongo_deleted = await _hard_delete_mongo_by_field([{"user_id": user_id}], skip_auth_db=False)

    return {
        "success": True,
        "message": f"User '{user_email or user_id}' and {len(deleted_shops)} owned shop(s) permanently deleted from all databases.",
        "deleted_by": admin["email"],
        "user_id": user_id,
        "deleted_shops_count": len(deleted_shops),
        "pg_related_deleted": pg_counts,
        "mongo_deleted": mongo_deleted,
    }
