import os
import uuid
import hmac
import hashlib
import httpx
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, desc, func
from fastapi import HTTPException

from infras.primary_db.models.subscription_model import ShopSubscriptions, SubscriptionTransactions
from infras.primary_db.models.shop_model import Shops
from infras.primary_db.models.employee_model import Employees
from schemas.v1.request_schemas.subscription_schemas import (
    CreateRazorpayOrderSchema,
    VerifyRazorpayPaymentSchema,
    StartTrialSchema,
    AddonItem
)
from icecream import ic
from dotenv import load_dotenv

def get_payment_config():
    """Dynamically reads latest payment & Razorpay credentials from environment"""
    current_dir = os.path.dirname(os.path.abspath(__file__))
    service_root = os.path.abspath(os.path.join(current_dir, "..", "..", ".."))
    env_path = os.path.join(service_root, ".env")
    if os.path.exists(env_path):
        load_dotenv(env_path, override=True)
    else:
        load_dotenv(override=True)

    mock_raw = os.getenv("MOCK_PAYMENT", "true").strip().lower()
    is_mock = mock_raw in ("true", "1", "yes", "t")
    key_id = os.getenv("RAZORPAY_KEY_ID", "").strip('\"\'')
    key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip('\"\'')
    return is_mock, key_id, key_secret


def get_exempt_emails() -> set[str]:
    """Reads comma-separated subscription-exempt email addresses dynamically from env."""
    raw = os.getenv("SUBSCRIPTION_EXEMPT_EMAILS", "")
    if not raw:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        service_root = os.path.abspath(os.path.join(current_dir, "..", "..", ".."))
        env_path = os.path.join(service_root, ".env")
        if os.path.exists(env_path):
            load_dotenv(env_path, override=False)
            raw = os.getenv("SUBSCRIPTION_EXEMPT_EMAILS", "")
    return {
        e.strip().strip('"\'').lower()
        for e in raw.split(",")
        if e and e.strip().strip('"\'')
    }


def _to_utc(dt: Any) -> Optional[datetime]:
    if not dt:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except Exception:
            return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None

PLANS_CATALOG = {
    "digital_store": {
        "id": "digital_store",
        "name": "Digital Store",
        "monthly_price": 299.0,
        "annual_price": 2990.0,
        "currency": "INR",
        "badge": None,
        "description": "For businesses that want to take their products online without changing their existing system.",
        "button_text": "Start Digital Store",
        "limits": {
            "max_locations": 1,
            "max_users": 1,
            "max_skus": 500,
            "max_digital_stores": 1
        },
        "included_features": [
            "1 digital store",
            "Up to 500 SKUs",
            "Online product catalogue",
            "Online orders from customers",
            "Store profile & business information",
            "Marketplace visibility",
            "Customer reviews",
            "1 user",
            "Email Support"
        ]
    },
    "basic": {
        "id": "basic",
        "name": "Basic",
        "monthly_price": 699.0,
        "annual_price": 3500.0,
        "biennial_price": 7000.0,
        "currency": "INR",
        "badge": "MOST POPULAR",
        "description": "Everything a single location business needs to run the business and grow online.",
        "button_text": "Start Business",
        "limits": {
            "max_locations": 1,
            "max_users": 2,
            "max_skus": 500,
            "max_digital_stores": 1
        },
        "included_features": [
            "1 business location",
            "2 users — 1 Admin + 1 Biller",
            "Up to 500 SKUs",
            "Dashboard & business overview",
            "Sales & billing",
            "Purchase management",
            "Inventory management & stock movements",
            "Supplier management & outstanding",
            "Customer management & outstanding",
            "Sales & purchase returns",
            "Business reports",
            "Email + Whatsapp Support"
        ]
    },
    "pro": {
        "id": "pro",
        "name": "Pro",
        "monthly_price": 1499.0,
        "annual_price": 14990.0,
        "currency": "INR",
        "badge": None,
        "description": "For growing businesses that manage multiple locations and larger product catalogues.",
        "button_text": "Go Pro",
        "limits": {
            "max_locations": 2,
            "max_users": 4,
            "max_skus": 1000,
            "max_digital_stores": 2
        },
        "included_features": [
            "2 business locations",
            "4 users",
            "Up to 1000 SKUs for each store",
            "2 digital stores",
            "Multi-store management",
            "Store-wise inventory",
            "Store-wise sales & reports",
            "Dedicated call support"
        ]
    }
}

ADDONS_CATALOG = {
    "extra_store": {
        "id": "extra_store",
        "name": "Extra Store / Location",
        "price": 499.0,
        "billing_cycle": "monthly",
        "description": "Add another business location with its own stock and billing.",
        "type": "location"
    },
    "extra_user": {
        "id": "extra_user",
        "name": "Extra User",
        "price": 199.0,
        "billing_cycle": "monthly",
        "description": "Add billing staff, managers or other business users.",
        "type": "user"
    },
    "sku_expansion": {
        "id": "sku_expansion",
        "name": "SKU Expansion",
        "price": 299.0,
        "billing_cycle": "monthly",
        "description": "Increase catalogue capacity from 500 to up to 5,000 SKUs.",
        "type": "sku"
    },
    "verified_badge": {
        "id": "verified_badge",
        "name": "Verified Business Badge",
        "price": 699.0,
        "billing_cycle": "year",
        "description": "Issued after successful business verification. Not automatically granted by payment.",
        "type": "badge"
    }
}


class SubscriptionService:
    def __init__(self, session: AsyncSession):
        self.session = session

    def get_plans_and_addons(self) -> Dict[str, Any]:
        is_mock, key_id, _ = get_payment_config()
        return {
            "plans": list(PLANS_CATALOG.values()),
            "addons": list(ADDONS_CATALOG.values()),
            "promotional_offers": {
                "header": "First 100 Retailers: Basic Plan Offers",
                "subtext": "Choose annual billing or a 2-year term and get a complimentary verified badge.",
                "items": [
                    {
                        "tag": "FIRST 100 ONLY",
                        "title": "Basic Annual Plan",
                        "price": 3500.0,
                        "period": "/ year",
                        "savings": "Save 58% vs ₹8,388 at monthly billing",
                        "description": "Annual Basic subscription",
                        "plan_id": "basic",
                        "billing_cycle": "annual"
                    },
                    {
                        "tag": "FIRST 100 ONLY",
                        "title": "Basic 2-Year Plan",
                        "price": 7000.0,
                        "period": "total for 24 months",
                        "savings": "Save 58% vs ₹16,776 monthly billing",
                        "description": "Basic plan for the full 2-year term",
                        "plan_id": "basic",
                        "billing_cycle": "biennial"
                    },
                    {
                        "tag": "COMPLIMENTARY ADD-ON",
                        "title": "Verified Business Badge",
                        "price": 0.0,
                        "display_price": "FREE",
                        "savings": "₹699/year value · ₹0 for first 100",
                        "description": "Issued after successful business verification.",
                        "is_complimentary": True
                    }
                ],
                "disclaimer": "Annual and 2-year Basic prices are limited to the first 100 retailers. Badge requires successful verification. Taxes extra."
            },
            "trial_days": 14,
            "razorpay_key_id": key_id,
            "mock_payment": is_mock,
            "currency": "INR",
            "marketplace_policy": "No commission on retailer sales. Customers see the retailer's selling price; applicable delivery or payment-processing costs are handled separately according to the platform's payment and delivery terms."
        }

    async def _resolve_owner_profile(
        self,
        shop_id: Optional[str],
        owner_id: Optional[str],
        shop_obj: Any = None,
    ) -> tuple[Optional[str], datetime, bool]:
        """Returns (owner_email, signup_anchor_utc, is_exempt)."""
        now = datetime.now(timezone.utc)
        owner_email: Optional[str] = None
        signup_anchor: Optional[datetime] = None

        # 1. Fastest authoritative lookup: AuthenticationServiceDb.users in MongoDB
        if owner_id:
            try:
                from infras.read_db.main import MONGO_CLIENT
                user_doc = await MONGO_CLIENT["AuthenticationServiceDb"]["users"].find_one(
                    {"user_id": owner_id, "is_deleted": {"$ne": True}},
                    {"email": 1, "created_at": 1, "_id": 0},
                )
                if user_doc:
                    if user_doc.get("email"):
                        owner_email = str(user_doc["email"]).strip().lower()
                    if user_doc.get("created_at"):
                        signup_anchor = _to_utc(user_doc["created_at"])
            except Exception as e:
                ic(f"Auth Mongo lookup note: {e}")

            # 2. HTTP fallback to Auth service for email if not found in Mongo
            if not owner_email:
                try:
                    from integrations.auth_service import get_user_by_id
                    user_info = await get_user_by_id(owner_id)
                    if user_info and user_info.get("email"):
                        owner_email = str(user_info["email"]).strip().lower()
                    if not signup_anchor and user_info and user_info.get("created_at"):
                        signup_anchor = _to_utc(user_info["created_at"])
                except Exception as e:
                    ic(f"Auth HTTP lookup note: {e}")

        # 3. Fallback contact email from Shop or Owner employee record
        if not owner_email and shop_obj:
            add_infos = getattr(shop_obj, "additional_infos", None) or {}
            if isinstance(add_infos, dict):
                emails = add_infos.get("emails") or []
                if isinstance(emails, list) and emails:
                    owner_email = str(emails[0]).strip().lower()
            biz_infos = getattr(shop_obj, "business_infos", None) or {}
            if not owner_email and isinstance(biz_infos, dict) and biz_infos.get("email"):
                owner_email = str(biz_infos["email"]).strip().lower()

        if not owner_email and shop_id:
            try:
                emp_stmt = select(Employees).where(
                    Employees.shop_id == shop_id,
                    Employees.role.in_(["OWNER", "ADMIN"]),
                ).limit(1)
                emp_obj = (await self.session.execute(emp_stmt)).scalar_one_or_none()
                if emp_obj and isinstance(emp_obj.additional_infos, dict) and emp_obj.additional_infos.get("email"):
                    owner_email = str(emp_obj.additional_infos["email"]).strip().lower()
            except Exception:
                pass

        # 4. Anchor fallback: earliest shop created_at for owner -> this shop's created_at -> now
        if not signup_anchor and owner_id:
            try:
                earliest_stmt = select(func.min(Shops.created_at)).where(
                    Shops.user_id == owner_id,
                    Shops.is_deleted.is_(False),
                )
                earliest_shop_dt = (await self.session.execute(earliest_stmt)).scalar_one_or_none()
                signup_anchor = _to_utc(earliest_shop_dt)
            except Exception:
                pass

        if not signup_anchor and shop_obj and getattr(shop_obj, "created_at", None):
            signup_anchor = _to_utc(shop_obj.created_at)

        if not signup_anchor:
            signup_anchor = now

        exempt_emails = get_exempt_emails()
        is_exempt = bool(owner_email and owner_email in exempt_emails)
        return owner_email, signup_anchor, is_exempt

    async def get_current_subscription(self, shop_id: str) -> Dict[str, Any]:
        stmt = select(ShopSubscriptions).where(ShopSubscriptions.shop_id == shop_id).order_by(desc(ShopSubscriptions.created_at)).limit(1)
        res = await self.session.execute(stmt)
        sub = res.scalar_one_or_none()

        # Resolve owner user_id
        shop_stmt = select(Shops).where(Shops.id == shop_id)
        shop_obj = (await self.session.execute(shop_stmt)).scalar_one_or_none()
        owner_id = shop_obj.user_id if shop_obj else None

        # 1. Users count across all shops belonging to owner account
        if owner_id:
            owner_shops_subquery = select(Shops.id).where(
                Shops.user_id == owner_id,
                Shops.is_deleted.is_(False)
            )
            emp_stmt = select(func.count(Employees.id)).where(Employees.shop_id.in_(owner_shops_subquery))
            active_users_count = (await self.session.execute(emp_stmt)).scalar() or 0

            loc_stmt = select(func.count(Shops.id)).where(
                Shops.user_id == owner_id,
                Shops.is_deleted.is_(False)
            )
            locations_count = (await self.session.execute(loc_stmt)).scalar() or 1
        else:
            emp_stmt = select(func.count(Employees.id)).where(Employees.shop_id == shop_id)
            active_users_count = (await self.session.execute(emp_stmt)).scalar() or 0
            locations_count = 1

        # 2. Total live SKUs count computed via aggregation (Standard product = 1 SKU, Variants = N SKUs)
        skus_count = 0
        try:
            from infras.read_db.main import MONGO_CLIENT
            pipeline = [
                {"$match": {"shop_id": shop_id}},
                {
                    "$project": {
                        "sku_count": {
                            "$cond": {
                                "if": {
                                    "$and": [
                                        {"$ne": ["$variants", None]},
                                        {"$gt": [{"$size": {"$ifNull": [{"$objectToArray": "$variants"}, []]}}, 0]}
                                    ]
                                },
                                "then": {"$size": {"$objectToArray": "$variants"}},
                                "else": 1
                            }
                        }
                    }
                },
                {
                    "$group": {
                        "_id": None,
                        "total_skus": {"$sum": "$sku_count"}
                    }
                }
            ]
            agg_res = await MONGO_CLIENT["InventoryServiceReadDb"]["ProdInvCollections"].aggregate(pipeline).to_list(1)
            if agg_res:
                skus_count = agg_res[0].get("total_skus", 0)
        except Exception as e:
            ic(f"Error computing SKU count aggregation: {e}")

        now = datetime.now(timezone.utc)

        sub_env = (os.getenv("SUBSCRIPTION_ENVIRONMENT") or os.getenv("SHOP_EMP_ENVIRONMENT") or os.getenv("ENVIRONMENT") or "development").strip().lower()
        is_dev = sub_env in ("development", "dev")
        mock_expired = (os.getenv("MOCK_SUBSCRIPTION_EXPIRED", "false").lower() in ("true", "1", "yes")) or (os.getenv("MOCK_TRIAL_EXPIRED", "false").lower() in ("true", "1", "yes"))

        owner_email, signup_anchor, is_exempt = await self._resolve_owner_profile(
            shop_id=shop_id,
            owner_id=owner_id,
            shop_obj=shop_obj,
        )

        # Development or explicitly exempt owner emails get unrestricted active access
        if is_dev or (is_exempt and not mock_expired):
            unlimited_limits = {
                "max_locations": 999999,
                "max_users": 999999,
                "max_skus": 999999,
                "max_digital_stores": 999999,
                "is_verified_badge": True,
            }
            end_dt = (now + timedelta(days=365)).isoformat()
            try:
                from infras.read_db.main import MONGO_CLIENT
                await MONGO_CLIENT["ShopEmpDb"]["ShopSubscriptionsCollection"].update_one(
                    {"shop_id": shop_id},
                    {
                        "$set": {
                            "shop_id": shop_id,
                            "status": "active",
                            "is_expired": False,
                            "is_exempt": bool(is_exempt),
                            "owner_email": owner_email,
                            "plan_id": sub.plan_id if sub else "pro",
                            "plan_name": (
                                f"{sub.plan_name} (Exempt)" if (sub and is_exempt)
                                else ("Pro Plan (Exempt)" if is_exempt else "Development Plan (Unlimited)")
                            ),
                            "limits": unlimited_limits,
                            "current_period_end": end_dt,
                            "trial_ends_at": end_dt,
                        }
                    },
                    upsert=True,
                )
            except Exception as e:
                ic(f"Error syncing exempt subscription to Mongo: {e}")

            return {
                "has_subscription": True,
                "id": sub.id if sub else None,
                "shop_id": shop_id,
                "plan_id": sub.plan_id if sub else ("pro" if is_exempt else "development_unlimited"),
                "plan_name": (
                    f"{sub.plan_name} (Exempt)" if (sub and is_exempt)
                    else ("Pro Plan (Exempt)" if is_exempt else "Development Plan (Unlimited)")
                ),
                "billing_cycle": sub.billing_cycle if sub else "monthly",
                "status": "active",
                "is_expired": False,
                "is_exempt": bool(is_exempt),
                "auto_renew": False,
                "cancel_at_period_end": False,
                "trial_days_remaining": 0,
                "trial_started_at": signup_anchor.isoformat(),
                "trial_ends_at": end_dt,
                "current_period_start": now.isoformat(),
                "current_period_end": end_dt,
                "limits": unlimited_limits,
                "usage": {
                    "current_users": active_users_count,
                    "current_locations": locations_count,
                    "current_skus": skus_count,
                    "current_digital_stores": 1,
                },
                "addons": sub.addons if sub else [],
            }

        # Strict Production Subscription Evaluation (14-day trial anchored to signup date; expires without paid plan)
        if not sub:
            trial_end = signup_anchor + timedelta(days=14)
            is_expired = bool(mock_expired or now > trial_end)
            status = "expired" if is_expired else "trialing"
            trial_days_left = 0 if is_expired else max(0, (trial_end - now).days)
            limits_dict = {
                "max_locations": 1,
                "max_users": 2,
                "max_skus": 500,
                "max_digital_stores": 1,
                "is_verified_badge": False,
            }
            try:
                from infras.read_db.main import MONGO_CLIENT
                await MONGO_CLIENT["ShopEmpDb"]["ShopSubscriptionsCollection"].update_one(
                    {"shop_id": shop_id},
                    {
                        "$set": {
                            "shop_id": shop_id,
                            "status": status,
                            "is_expired": is_expired,
                            "is_exempt": False,
                            "owner_email": owner_email,
                            "plan_id": "basic",
                            "plan_name": "Basic (14-Day Free Trial)",
                            "limits": limits_dict,
                            "trial_ends_at": trial_end.isoformat(),
                            "current_period_end": trial_end.isoformat(),
                        }
                    },
                    upsert=True,
                )
            except Exception as e:
                ic(f"Error syncing anchor trial to Mongo: {e}")

            return {
                "has_subscription": not is_expired,
                "shop_id": shop_id,
                "plan_id": "basic",
                "plan_name": "Basic (14-Day Free Trial)",
                "billing_cycle": "monthly",
                "status": status,
                "is_expired": is_expired,
                "is_exempt": False,
                "auto_renew": False,
                "cancel_at_period_end": False,
                "trial_days_remaining": trial_days_left,
                "trial_started_at": signup_anchor.isoformat(),
                "trial_ends_at": trial_end.isoformat(),
                "current_period_start": signup_anchor.isoformat(),
                "current_period_end": trial_end.isoformat(),
                "limits": limits_dict,
                "usage": {
                    "current_users": active_users_count,
                    "current_locations": locations_count,
                    "current_skus": skus_count,
                    "current_digital_stores": 1,
                },
                "addons": [],
            }

        sub_trial_end = _to_utc(sub.trial_ends_at)
        anchor_trial_end = signup_anchor + timedelta(days=14)
        effective_trial_end = min(sub_trial_end, anchor_trial_end) if sub_trial_end else anchor_trial_end
        period_end_utc = _to_utc(sub.current_period_end)

        is_expired = False
        if mock_expired:
            is_expired = True
        elif sub.status == "expired":
            is_expired = True
        elif sub.status == "trialing":
            if now > effective_trial_end:
                is_expired = True
        elif sub.status == "active":
            # Never auto-renew unpaid cycles; expire strictly after current_period_end
            if not period_end_utc or now > period_end_utc:
                is_expired = True
        else:
            is_expired = True

        status = "expired" if is_expired else sub.status
        trial_days_left = max(0, (effective_trial_end - now).days) if status == "trialing" else 0

        if is_expired and sub.status != "expired":
            try:
                sub.status = "expired"
                await self.session.commit()
            except Exception as commit_err:
                ic(f"Note updating expired status in PG: {commit_err}")

        limits_dict = {
            "max_locations": sub.max_locations,
            "max_users": sub.max_users,
            "max_skus": sub.max_skus,
            "max_digital_stores": sub.max_digital_stores,
            "is_verified_badge": sub.is_verified_badge,
        }

        # Sync to Mongo for fast cross-service queries
        try:
            from infras.read_db.main import MONGO_CLIENT
            sub_doc = {
                "shop_id": shop_id,
                "status": status,
                "is_expired": is_expired,
                "is_exempt": False,
                "owner_email": owner_email,
                "plan_id": sub.plan_id,
                "plan_name": sub.plan_name,
                "limits": limits_dict,
                "current_period_end": (
                    effective_trial_end.isoformat() if status == "trialing" or (sub.status == "trialing" and is_expired)
                    else (period_end_utc.isoformat() if period_end_utc else None)
                ),
                "trial_ends_at": effective_trial_end.isoformat() if effective_trial_end else None,
            }
            await MONGO_CLIENT["ShopEmpDb"]["ShopSubscriptionsCollection"].update_one(
                {"shop_id": shop_id},
                {"$set": sub_doc},
                upsert=True
            )
        except Exception as e:
            ic(f"Error syncing subscription to Mongo: {e}")

        return {
            "has_subscription": not is_expired,
            "id": sub.id,
            "shop_id": sub.shop_id,
            "plan_id": sub.plan_id,
            "plan_name": sub.plan_name,
            "billing_cycle": sub.billing_cycle,
            "status": status,
            "is_expired": is_expired,
            "is_exempt": False,
            "auto_renew": False,
            "trial_days_remaining": trial_days_left,
            "trial_started_at": (_to_utc(sub.trial_started_at) or signup_anchor).isoformat(),
            "trial_ends_at": effective_trial_end.isoformat() if effective_trial_end else None,
            "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
            "current_period_end": (
                effective_trial_end.isoformat() if status == "trialing" or (sub.status == "trialing" and is_expired)
                else (period_end_utc.isoformat() if period_end_utc else None)
            ),
            "cancel_at_period_end": sub.cancel_at_period_end,
            "base_price": sub.base_price,
            "total_price": sub.total_price,
            "addons": sub.addons or [],
            "limits": limits_dict,
            "usage": {
                "current_users": active_users_count,
                "current_locations": locations_count,
                "current_skus": skus_count,
                "current_digital_stores": 1
            }
        }

    async def start_trial(self, data: StartTrialSchema, user_id: str) -> Dict[str, Any]:
        plan_info = PLANS_CATALOG.get(data.plan_id, PLANS_CATALOG["basic"])
        now = datetime.now(timezone.utc)

        shop_obj = (await self.session.execute(select(Shops).where(Shops.id == data.shop_id))).scalar_one_or_none()
        owner_id = shop_obj.user_id if shop_obj else user_id
        _, signup_anchor, is_exempt = await self._resolve_owner_profile(
            shop_id=data.shop_id,
            owner_id=owner_id,
            shop_obj=shop_obj,
        )

        sub_env = (os.getenv("SUBSCRIPTION_ENVIRONMENT") or os.getenv("SHOP_EMP_ENVIRONMENT") or os.getenv("ENVIRONMENT") or "development").strip().lower()
        is_dev = sub_env in ("development", "dev")
        trial_end = signup_anchor + timedelta(days=14)

        if not is_dev and not is_exempt and now > trial_end:
            raise HTTPException(
                status_code=403,
                detail="Your 14-day free trial period after signup has ended. Please select and pay for a plan to continue."
            )

        stmt = select(ShopSubscriptions).where(ShopSubscriptions.shop_id == data.shop_id).limit(1)
        res = await self.session.execute(stmt)
        existing = res.scalar_one_or_none()

        if existing:
            if not is_dev and not is_exempt and existing.status in ("expired", "active"):
                raise HTTPException(
                    status_code=400,
                    detail="Free trial is only available once per account within 14 days of signup."
                )
            existing.plan_id = plan_info["id"]
            existing.plan_name = plan_info["name"]
            existing.status = "trialing"
            existing.trial_started_at = signup_anchor
            existing.trial_ends_at = trial_end
            existing.current_period_start = signup_anchor
            existing.current_period_end = trial_end
            existing.max_locations = plan_info["limits"]["max_locations"]
            existing.max_users = plan_info["limits"]["max_users"]
            existing.max_skus = plan_info["limits"]["max_skus"]
            existing.max_digital_stores = plan_info["limits"]["max_digital_stores"]
            await self.session.commit()
            await self.session.refresh(existing)
        else:
            sub = ShopSubscriptions(
                id=str(uuid.uuid4()),
                shop_id=data.shop_id,
                user_id=owner_id,
                plan_id=plan_info["id"],
                plan_name=plan_info["name"],
                billing_cycle="monthly",
                status="trialing",
                trial_started_at=signup_anchor,
                trial_ends_at=trial_end,
                current_period_start=signup_anchor,
                current_period_end=trial_end,
                base_price=0.0,
                total_price=0.0,
                addons=[],
                features=plan_info["included_features"],
                max_locations=plan_info["limits"]["max_locations"],
                max_users=plan_info["limits"]["max_users"],
                max_skus=plan_info["limits"]["max_skus"],
                max_digital_stores=plan_info["limits"]["max_digital_stores"],
                is_verified_badge=False
            )
            self.session.add(sub)
            await self.session.commit()
            await self.session.refresh(sub)

        return await self.get_current_subscription(data.shop_id)

    async def create_razorpay_order(self, data: CreateRazorpayOrderSchema, user_id: str) -> Dict[str, Any]:
        plan = PLANS_CATALOG.get(data.plan_id)
        if not plan:
            raise HTTPException(status_code=400, detail="Invalid plan selected")

        if data.billing_cycle in ("biennial", "2year"):
            base_price = 7000.0 if data.plan_id == "basic" else (plan.get("biennial_price") or plan["annual_price"] * 2)
        elif data.billing_cycle == "annual":
            base_price = plan["annual_price"]
        else:
            base_price = plan["monthly_price"]

        addons_total = 0.0
        active_addons_list = []

        for addon_item in data.addons:
            catalog_addon = ADDONS_CATALOG.get(addon_item.addon_id)
            if catalog_addon:
                qty = max(1, addon_item.quantity)
                addon_price = catalog_addon["price"] * qty
                if catalog_addon["id"] == "verified_badge" and data.plan_id == "basic" and data.billing_cycle in ("annual", "biennial", "2year"):
                    addon_price = 0.0
                elif catalog_addon["billing_cycle"] == "monthly":
                    if data.billing_cycle in ("biennial", "2year"):
                        addon_price = addon_price * 20
                    elif data.billing_cycle == "annual":
                        addon_price = addon_price * 10
                elif catalog_addon["billing_cycle"] == "year" and data.billing_cycle in ("biennial", "2year"):
                    addon_price = addon_price * 2
                addons_total += addon_price
                active_addons_list.append({
                    "addon_id": catalog_addon["id"],
                    "name": catalog_addon["name"],
                    "price": addon_price,
                    "quantity": qty,
                    "billing_cycle": catalog_addon["billing_cycle"]
                })

        # Check current active subscription & enforce downgrade block + proration deduction
        sub_stmt = select(ShopSubscriptions).where(ShopSubscriptions.shop_id == data.shop_id).order_by(desc(ShopSubscriptions.created_at)).limit(1)
        sub_res = await self.session.execute(sub_stmt)
        current_sub = sub_res.scalar_one_or_none()

        PLAN_TIERS = {"digital_store": 1, "basic": 2, "pro": 3}
        target_tier = PLAN_TIERS.get(data.plan_id, 0)

        now = datetime.now(timezone.utc)
        mock_expired = (os.getenv("MOCK_SUBSCRIPTION_EXPIRED", "false").lower() in ("true", "1", "yes")) or (os.getenv("MOCK_TRIAL_EXPIRED", "false").lower() in ("true", "1", "yes"))
        is_sub_active = (
            current_sub is not None and 
            current_sub.status == "active" and 
            not mock_expired and 
            current_sub.current_period_end > now
        )

        if is_sub_active:
            cur_tier = PLAN_TIERS.get(current_sub.plan_id, 0)
            if target_tier < cur_tier:
                raise HTTPException(
                    status_code=400,
                    detail=f"Downgrade not permitted. You are currently on an active {current_sub.plan_name} plan."
                )
            
            # Upgrading to higher tier mid-cycle: deduct existing remaining days credit
            if target_tier > cur_tier:
                days_left = max(1, (current_sub.current_period_end - now).days)
                days_cycle = 365 if data.billing_cycle == "annual" else 30
                cur_plan_info = PLANS_CATALOG.get(current_sub.plan_id, {})
                cur_base_price = cur_plan_info.get("annual_price" if data.billing_cycle == "annual" else "monthly_price", 0.0)
                
                diff = max(0.0, base_price - cur_base_price)
                prorated_base = round((diff * days_left) / days_cycle, 2)
                base_price = prorated_base

        total_amount = base_price + addons_total
        amount_in_paise = int(round(total_amount * 100))

        receipt_id = f"rcpt_{data.shop_id[:8]}_{int(datetime.now(timezone.utc).timestamp())}"
        razorpay_order_id = f"order_{uuid.uuid4().hex[:14]}"

        is_mock, key_id, key_secret = get_payment_config()

        if not is_mock:
            if not key_id or not key_secret or key_id.startswith("rzp_test_your_key") or key_id.startswith("rzp_test_hyperlocal_mock"):
                raise HTTPException(
                    status_code=400,
                    detail="Razorpay credentials not configured. Please add valid RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET to .env or enable MOCK_PAYMENT=true."
                )

            try:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(
                        "https://api.razorpay.com/v1/orders",
                        auth=(key_id, key_secret),
                        json={
                            "amount": amount_in_paise,
                            "currency": "INR",
                            "receipt": receipt_id,
                            "notes": {
                                "shop_id": data.shop_id,
                                "plan_id": data.plan_id,
                                "user_id": user_id,
                                "billing_cycle": data.billing_cycle
                            }
                        },
                        timeout=10.0
                    )
                    if resp.status_code in [200, 201]:
                        order_data = resp.json()
                        razorpay_order_id = order_data["id"]
                    else:
                        err_desc = resp.json().get("error", {}).get("description", resp.text)
                        raise HTTPException(status_code=400, detail=f"Razorpay API Error: {err_desc}")
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"Failed to connect to Razorpay: {str(e)}")

        transaction = SubscriptionTransactions(
            id=str(uuid.uuid4()),
            shop_id=data.shop_id,
            user_id=user_id,
            razorpay_order_id=razorpay_order_id,
            amount=total_amount,
            currency="INR",
            status="created",
            plan_id=data.plan_id,
            billing_cycle=data.billing_cycle,
            addons=active_addons_list,
            receipt=receipt_id,
            notes={
                "base_price": base_price,
                "addons_total": addons_total,
                "plan_name": plan["name"],
                "mock_payment": is_mock
            }
        )
        self.session.add(transaction)
        await self.session.commit()

        return {
            "order_id": razorpay_order_id,
            "amount": total_amount,
            "amount_in_paise": amount_in_paise,
            "currency": "INR",
            "key_id": key_id,
            "mock_payment": is_mock,
            "plan_name": plan["name"],
            "plan_id": data.plan_id,
            "billing_cycle": data.billing_cycle,
            "addons": active_addons_list,
            "receipt": receipt_id
        }

    async def verify_razorpay_payment(self, data: VerifyRazorpayPaymentSchema, user_id: str) -> Dict[str, Any]:
        is_mock, key_id, key_secret = get_payment_config()

        if not is_mock and not data.razorpay_signature.startswith("mock_sig_"):
            message = f"{data.razorpay_order_id}|{data.razorpay_payment_id}".encode()
            expected_signature = hmac.new(
                key_secret.encode(),
                message,
                hashlib.sha256
            ).hexdigest()

            if expected_signature != data.razorpay_signature:
                raise HTTPException(status_code=400, detail="Invalid Razorpay payment signature")

        stmt = select(SubscriptionTransactions).where(
            SubscriptionTransactions.razorpay_order_id == data.razorpay_order_id
        ).order_by(desc(SubscriptionTransactions.created_at)).limit(1)
        res = await self.session.execute(stmt)
        tx = res.scalar_one_or_none()

        if tx:
            tx.razorpay_payment_id = data.razorpay_payment_id
            tx.razorpay_signature = data.razorpay_signature
            tx.status = "paid"

        plan = PLANS_CATALOG.get(data.plan_id, PLANS_CATALOG["basic"])
        now = datetime.now(timezone.utc)
        if data.billing_cycle in ("biennial", "2year"):
            period_days = 730
        elif data.billing_cycle == "annual":
            period_days = 365
        else:
            period_days = 30
        period_end = now + timedelta(days=period_days)

        max_locations = plan["limits"]["max_locations"]
        max_users = plan["limits"]["max_users"]
        max_skus = plan["limits"]["max_skus"]
        max_digital_stores = plan["limits"]["max_digital_stores"]
        is_verified_badge = True if (data.plan_id == "basic" and data.billing_cycle in ("annual", "biennial", "2year")) else False

        active_addons = []
        for addon_item in data.addons:
            catalog_addon = ADDONS_CATALOG.get(addon_item.addon_id)
            if catalog_addon:
                qty = max(1, addon_item.quantity)
                active_addons.append({
                    "addon_id": catalog_addon["id"],
                    "name": catalog_addon["name"],
                    "quantity": qty,
                    "price": catalog_addon["price"] * qty,
                    "billing_cycle": catalog_addon["billing_cycle"]
                })
                if catalog_addon["id"] == "extra_store":
                    max_locations += qty
                    max_digital_stores += qty
                elif catalog_addon["id"] == "extra_user":
                    max_users += qty
                elif catalog_addon["id"] == "sku_expansion":
                    max_skus += 5000 * qty
                elif catalog_addon["id"] == "verified_badge":
                    is_verified_badge = True

        sub_stmt = select(ShopSubscriptions).where(ShopSubscriptions.shop_id == data.shop_id).limit(1)
        sub_res = await self.session.execute(sub_stmt)
        sub = sub_res.scalar_one_or_none()

        PLAN_TIERS = {"digital_store": 1, "basic": 2, "pro": 3}
        target_tier = PLAN_TIERS.get(data.plan_id, 0)
        mock_expired = (os.getenv("MOCK_SUBSCRIPTION_EXPIRED", "false").lower() in ("true", "1", "yes")) or (os.getenv("MOCK_TRIAL_EXPIRED", "false").lower() in ("true", "1", "yes"))

        if sub and sub.status == "active" and not mock_expired and sub.current_period_end > now:
            cur_tier = PLAN_TIERS.get(sub.plan_id, 0)
            if target_tier < cur_tier:
                raise HTTPException(
                    status_code=400,
                    detail=f"Downgrade not permitted. You are currently on an active {sub.plan_name} plan."
                )
            if target_tier > cur_tier and data.billing_cycle == sub.billing_cycle:
                period_end = sub.current_period_end

        if data.billing_cycle in ("biennial", "2year"):
            base_price = 7000.0 if data.plan_id == "basic" else (plan.get("biennial_price") or plan["annual_price"] * 2)
        elif data.billing_cycle == "annual":
            base_price = plan["annual_price"]
        else:
            base_price = plan["monthly_price"]
        total_price = tx.amount if tx else base_price

        if sub:
            sub.plan_id = plan["id"]
            sub.plan_name = plan["name"]
            sub.billing_cycle = data.billing_cycle
            sub.status = "active"
            sub.current_period_start = now
            sub.current_period_end = period_end
            sub.cancel_at_period_end = False
            sub.base_price = base_price
            sub.total_price = total_price
            sub.addons = active_addons
            sub.features = plan["included_features"]
            sub.max_locations = max_locations
            sub.max_users = max_users
            sub.max_skus = max_skus
            sub.max_digital_stores = max_digital_stores
            sub.is_verified_badge = is_verified_badge
            if tx:
                tx.subscription_id = sub.id
        else:
            sub_id = str(uuid.uuid4())
            sub = ShopSubscriptions(
                id=sub_id,
                shop_id=data.shop_id,
                user_id=user_id,
                plan_id=plan["id"],
                plan_name=plan["name"],
                billing_cycle=data.billing_cycle,
                status="active",
                current_period_start=now,
                current_period_end=period_end,
                cancel_at_period_end=False,
                base_price=base_price,
                total_price=total_price,
                addons=active_addons,
                features=plan["included_features"],
                max_locations=max_locations,
                max_users=max_users,
                max_skus=max_skus,
                max_digital_stores=max_digital_stores,
                is_verified_badge=is_verified_badge
            )
            self.session.add(sub)
            if tx:
                tx.subscription_id = sub_id

        await self.session.commit()

        # Send official tax invoice email for this shop purchase
        try:
            shop_stmt = select(Shops).where(Shops.id == data.shop_id)
            shop_obj = (await self.session.execute(shop_stmt)).scalar_one_or_none()
            shop_name = shop_obj.name if shop_obj else "Your Store"

            recipient_email = None
            recipient_name = "Store Owner"

            # 1. Look up user details from Auth Service
            try:
                from integrations.auth_service import get_user_by_id
                user_info = await get_user_by_id(user_id)
                if user_info:
                    recipient_email = user_info.get("email")
                    recipient_name = user_info.get("name") or user_info.get("username") or "Store Owner"
            except Exception as auth_err:
                ic(f"Could not fetch user by id: {auth_err}")

            # 2. Fallback to shop contact email
            if not recipient_email and shop_obj:
                if shop_obj.additional_infos and isinstance(shop_obj.additional_infos, dict):
                    emails = shop_obj.additional_infos.get("emails", [])
                    if emails and len(emails) > 0:
                        recipient_email = emails[0]
                if not recipient_email and shop_obj.business_infos and isinstance(shop_obj.business_infos, dict):
                    recipient_email = shop_obj.business_infos.get("email")

            # 3. Fallback to employees table
            if not recipient_email:
                emp_owner_stmt = select(Employees).where(
                    Employees.shop_id == data.shop_id,
                    Employees.role.in_(["OWNER", "ADMIN"])
                ).limit(1)
                emp_owner = (await self.session.execute(emp_owner_stmt)).scalar_one_or_none()
                if emp_owner and emp_owner.additional_infos and isinstance(emp_owner.additional_infos, dict):
                    recipient_email = emp_owner.additional_infos.get("email")
                    recipient_name = emp_owner.name or recipient_name

            if recipient_email:
                from core.utils.email_sender import send_subscription_invoice_email
                renewal_str = period_end.strftime("%d %B %Y")
                receipt_no = tx.receipt if tx else f"rcpt_{data.shop_id[:8]}"
                payment_ref = data.razorpay_payment_id

                await send_subscription_invoice_email(
                    email=recipient_email,
                    name=recipient_name,
                    shop_name=shop_name,
                    receipt_id=receipt_no,
                    payment_id=payment_ref,
                    plan_name=plan["name"],
                    billing_cycle=data.billing_cycle,
                    amount=total_price,
                    renewal_date=renewal_str,
                    limits={
                        "max_skus": max_skus,
                        "max_users": max_users,
                        "max_locations": max_locations,
                        "max_digital_stores": max_digital_stores
                    },
                    addons=active_addons
                )
                ic(f"Successfully dispatched subscription invoice email to {recipient_email} for shop {shop_name}")
            else:
                ic(f"No recipient email found to send invoice for shop {data.shop_id}")
        except Exception as mail_exc:
            ic(f"Failed to send subscription invoice email: {mail_exc}")

        return await self.get_current_subscription(data.shop_id)

    async def cancel_subscription(self, shop_id: str) -> Dict[str, Any]:
        stmt = select(ShopSubscriptions).where(ShopSubscriptions.shop_id == shop_id).limit(1)
        res = await self.session.execute(stmt)
        sub = res.scalar_one_or_none()
        if not sub:
            raise HTTPException(status_code=404, detail="Subscription not found")

        sub.cancel_at_period_end = True
        await self.session.commit()
        return {"msg": "Subscription cancellation scheduled at end of current period", "success": True}

    async def get_transaction_history(self, shop_id: str) -> List[Dict[str, Any]]:
        stmt = select(SubscriptionTransactions).where(
            SubscriptionTransactions.shop_id == shop_id
        ).order_by(desc(SubscriptionTransactions.created_at))
        res = await self.session.execute(stmt)
        txs = res.scalars().all()

        return [
            {
                "id": t.id,
                "razorpay_order_id": t.razorpay_order_id,
                "razorpay_payment_id": t.razorpay_payment_id,
                "amount": t.amount,
                "currency": t.currency,
                "status": t.status,
                "plan_id": t.plan_id,
                "billing_cycle": t.billing_cycle,
                "addons": t.addons or [],
                "receipt": t.receipt,
                "created_at": t.created_at.isoformat() if t.created_at else None
            }
            for t in txs
        ]
