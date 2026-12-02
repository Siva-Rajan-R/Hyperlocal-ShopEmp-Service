import os
from core.utils.user_context import get_activity_log_user_info
from infras.primary_db.repos.shop_repo import ShopRepo
from sqlalchemy import select, desc,update,delete,or_,and_,func,String
import math
from infras.primary_db.services.employee_service import EmployeeService
from schemas.v1.db_schemas.shop_schemas import CreateShopDbSchema,UpdateShopDbSchema,DeleteShopDbSchema
from schemas.v1.request_schemas.shop_schemas import (
    CreateShopSchema,UpdateShopSchema,GetAllShopsSchema,GetShopByIdSchema,DeleteShopSchema,
    GetShopByUserIdSchema,VerifyShoSchema,ShopFollowerSchema,GetBulkShopsByIdSchema,GetGeofencedShopsSchema,
    RequestShopDeletionSchema, ConfirmShopDeletionSchema
)
from schemas.v1.request_schemas.operating_hours_schemas import CreateOperatingHoursSchema, UpdateOperatingHoursSchema
from schemas.v1.request_schemas.delivery_schemas import CreateDeliverySchema, UpdateDeliverySchema
from schemas.v1.request_schemas.announcement_schemas import CreateAnnouncementSchema, UpdateAnnouncementSchema
from models.service_models.base_service_model import BaseServiceModel
from core.decorators.error_handler_dec import catch_errors
from infras.primary_db.models.employee_model import Employees
from infras.primary_db.models.shop_model import ShopOperatingHours, ShopDelivery
from fastapi.exceptions import HTTPException
from hyperlocal_platform.core.enums.timezone_enum import TimeZoneEnum
from sqlalchemy.ext.asyncio import AsyncSession
from hyperlocal_platform.core.utils.uuid_generator import generate_uuid
from typing import Any, Dict, Optional, List
from hyperlocal_platform.core.decorators.db_session_handler_dec import start_db_transaction
from icecream import ic


def mask_email(email: str) -> str:
    if not email or "@" not in email:
        return email or ""
    parts = email.split("@", 1)
    user = parts[0]
    domain = parts[1]
    if len(user) <= 2:
        masked_user = user[0] + "*"
    else:
        masked_user = user[0] + "*" * (len(user) - 2) + user[-1]
    return f"{masked_user}@{domain}"


class ShopService(BaseServiceModel):
    def __init__(self, session:AsyncSession):
        super().__init__(session)
        self.shop_repo_obj=ShopRepo(session=session)

    @staticmethod
    def mask_email(email: str) -> str:
        return mask_email(email)

    @staticmethod
    def _make_serializable(item):
        if not item:
            return item
        new_item = dict(item)
        for k, v in new_item.items():
            if hasattr(v, 'isoformat'):
                new_item[k] = v.isoformat()
            elif hasattr(v, 'strftime'):
                new_item[k] = str(v)
        return new_item

    async def _commit_if_in_transaction(self):
        # Prior read queries trigger SQLAlchemy autobegin, which causes @start_db_transaction
        # on subsequent repo calls to skip committing unless explicitly flushed/committed here.
        if self.session.in_transaction():
            await self.session.commit()

    async def _sync_delivery_options_to_mongo(self, shop_id: str):
        try:
            from infras.read_db.services.shop_service import ReadDbShopService
            pg_delivery = await self.shop_repo_obj.get_delivery_options(shop_id=shop_id) or []
            await ReadDbShopService().set_delivery_options(
                shop_id=shop_id,
                delivery_list=[self._make_serializable(d) for d in pg_delivery]
            )
        except Exception as e:
            ic(f"Failed to sync delivery options to MongoDB: {e}")

    async def _restore_relations_from_mongo_if_empty(
        self,
        shop_id: str,
        need_hours: bool = False,
        need_delivery: bool = False
    ) -> tuple[list[dict], list[dict]]:
        """Backfill Postgres operating hours / delivery options from MongoDB when Postgres is empty."""
        restored_hours: list[dict] = []
        restored_delivery: list[dict] = []
        if not need_hours and not need_delivery:
            return restored_hours, restored_delivery

        try:
            from infras.read_db.services.shop_service import ReadDbShopService
            read_service = ReadDbShopService()
            mongo_shop = await read_service.get_one(queries={"id": shop_id})
            if not mongo_shop:
                return restored_hours, restored_delivery

            if need_hours:
                mongo_hours = mongo_shop.get("operating_hours") or []
                for hr in mongo_hours:
                    if not isinstance(hr, dict) or not hr.get("day"):
                        continue
                    try:
                        hr_schema = CreateOperatingHoursSchema(
                            day=str(hr["day"]).upper(),
                            open_at=hr.get("open_at") or "09:00:00",
                            close_at=hr.get("close_at") or "21:00:00",
                        )
                        h_res = await self.shop_repo_obj.add_operating_hours(shop_id=shop_id, data=hr_schema)
                        if h_res:
                            restored_hours.append(dict(h_res))
                    except Exception as item_err:
                        ic(f"Skipping invalid operating hour from MongoDB during sync: {item_err}")

            if need_delivery:
                mongo_deliv = mongo_shop.get("delivery_options") or []
                allowed_fields = set(CreateDeliverySchema.model_fields.keys())
                for deliv in mongo_deliv:
                    if not isinstance(deliv, dict) or not deliv.get("type"):
                        continue
                    try:
                        deliv_data = {
                            k: v for k, v in deliv.items()
                            if k in allowed_fields and v is not None
                        }
                        deliv_schema = CreateDeliverySchema(**deliv_data)
                        d_res = await self.shop_repo_obj.add_delivery_options(shop_id=shop_id, data=deliv_schema)
                        if d_res:
                            restored_delivery.append(dict(d_res))
                    except Exception as item_err:
                        ic(f"Skipping invalid delivery option from MongoDB during sync: {item_err}")

            if restored_hours or restored_delivery:
                await self._commit_if_in_transaction()
                if restored_hours:
                    await read_service.set_operating_hours(
                        shop_id=shop_id,
                        hours_list=[self._make_serializable(h) for h in restored_hours]
                    )
                if restored_delivery:
                    await self._sync_delivery_options_to_mongo(shop_id=shop_id)
        except Exception as e:
            ic(f"Failed to restore relations from MongoDB for shop {shop_id}: {e}")

        return restored_hours, restored_delivery


    async def create(self, data:CreateShopSchema, user_id:str)-> dict | None:
        mock_expired = os.getenv("MOCK_SUBSCRIPTION_EXPIRED", "false").lower() in ("true", "1", "yes")

        from infras.primary_db.models.shop_model import Shops
        from infras.primary_db.models.subscription_model import ShopSubscriptions
        from infras.primary_db.services.subscription_service import SubscriptionService, _to_utc
        from datetime import datetime, timedelta, timezone

        sub_svc = SubscriptionService(session=self.session)
        _, signup_anchor, is_exempt = await sub_svc._resolve_owner_profile(shop_id=None, owner_id=user_id)

        if mock_expired and not is_exempt:
            raise HTTPException(
                status_code=403,
                detail="Subscription has expired. Creating new business locations is disabled until subscription is renewed."
            )

        # Check subscription environment: in development, creation is unlimited
        sub_env = (os.getenv("SUBSCRIPTION_ENVIRONMENT") or os.getenv("SHOP_EMP_ENVIRONMENT") or os.getenv("ENVIRONMENT") or "development").strip().lower()
        is_dev = sub_env in ("development", "dev")
        now_utc = datetime.now(timezone.utc)

        if not is_dev and not is_exempt:
            # Count existing shops owned by this user (excluding soft-deleted)
            existing_shops_stmt = select(func.count(Shops.id)).where(
                Shops.user_id == user_id,
                Shops.is_deleted.is_(False)
            )
            existing_count = (await self.session.execute(existing_shops_stmt)).scalar() or 0

            max_locations = 1
            sub_stmt = select(ShopSubscriptions).join(Shops, ShopSubscriptions.shop_id == Shops.id).where(
                Shops.user_id == user_id,
                Shops.is_deleted.is_(False)
            ).order_by(desc(ShopSubscriptions.created_at)).limit(1)
            user_sub = (await self.session.execute(sub_stmt)).scalar_one_or_none()
            if user_sub:
                sub_expired = (
                    user_sub.status == "expired"
                    or (user_sub.status == "trialing" and _to_utc(user_sub.trial_ends_at) and now_utc > _to_utc(user_sub.trial_ends_at))
                    or (user_sub.status == "active" and _to_utc(user_sub.current_period_end) and now_utc > _to_utc(user_sub.current_period_end))
                )
                if sub_expired:
                    raise HTTPException(
                        status_code=403,
                        detail="Subscription has expired. Creating new business locations is disabled until subscription is renewed."
                    )
                max_locations = user_sub.max_locations
            elif now_utc > (signup_anchor + timedelta(days=14)):
                raise HTTPException(
                    status_code=403,
                    detail="Your 14-day free trial after signup has expired. Please subscribe to a plan to continue."
                )

            if existing_count >= max_locations:
                raise HTTPException(
                    status_code=403,
                    detail=f"Business location limit reached ({existing_count}/{max_locations} locations). Please upgrade your plan or add an Extra Location add-on."
                )

        has_hours = data.operating_hours is not None and len(data.operating_hours) > 0
        has_delivery = data.delivery_options is not None and len(data.delivery_options) > 0
        if data.visible_online and (not has_hours or not has_delivery):
            raise HTTPException(
                status_code=400,
                detail="Shop operating hours and delivery options are mandatory when shop is visible online."
            )

        shop_id:str=generate_uuid()
        db_payload = data.model_dump(mode="json", exclude={"operating_hours", "delivery_options", "visibility_only", "is_ordering_enabled"})
        
        # Resolve visibility_only and is_ordering_enabled into additional_infos
        add_infos = db_payload.get("additional_infos") or {}
        vis_only = data.visibility_only if data.visibility_only is not None else add_infos.get("visibility_only", False)
        ord_enabled = data.is_ordering_enabled if data.is_ordering_enabled is not None else add_infos.get("is_ordering_enabled", not vis_only)
        if vis_only:
            ord_enabled = False
        add_infos["visibility_only"] = vis_only
        add_infos["is_ordering_enabled"] = ord_enabled
        db_payload["additional_infos"] = add_infos

        data_toadd=CreateShopDbSchema(
            **db_payload,
            id=shop_id,
            user_id=user_id
        )

        res=await self.shop_repo_obj.create(data=data_toadd)
        if res:
            res_dict = dict(res)
            # Map categories and datas
            cats = res_dict.get('categories', [])
            res_dict['category'] = cats[0] if cats else ''
            res_dict['visibility_only'] = vis_only
            res_dict['is_ordering_enabled'] = ord_enabled
            res_dict['image_urls'] = []

            hours_list = []
            if data.operating_hours:
                for hr in data.operating_hours:
                    h_res = await self.shop_repo_obj.add_operating_hours(shop_id=shop_id, data=hr)
                    if h_res:
                        hours_list.append(dict(h_res))
            delivery_list = []
            if data.delivery_options:
                for deliv in data.delivery_options:
                    d_res = await self.shop_repo_obj.add_delivery_options(shop_id=shop_id, data=deliv)
                    if d_res:
                        delivery_list.append(dict(d_res))

            await self._commit_if_in_transaction()
            
            # Sync to MongoDB
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                from infras.read_db.models.shop_model import ReadDbShopCreateModel
                
                def make_serializable(item):
                    if not item:
                        return item
                    new_item = dict(item)
                    for k, v in new_item.items():
                        if hasattr(v, 'isoformat'):
                            new_item[k] = v.isoformat()
                        elif hasattr(v, 'strftime'):
                            new_item[k] = str(v)
                    return new_item
                
                mongo_payload = ReadDbShopCreateModel(
                    id=res_dict["id"],
                    ui_id=res_dict.get("ui_id"),
                    sequence_id=res_dict.get("sequence_id"),
                    user_id=res_dict["user_id"],
                    name=res_dict["name"],
                    description=res_dict.get("description"),
                    tagline=res_dict.get("tagline"),
                    categories=res_dict.get("categories") or [],
                    business_infos=res_dict.get("business_infos") or {},
                    address=res_dict.get("address") or {},
                    banner_url=res_dict.get("banner_url"),
                    logo_url=res_dict.get("logo_url"),
                    additional_infos=add_infos,
                    return_policy=add_infos.get("return_policy") or add_infos.get("refund_policy") if isinstance(add_infos, dict) else None,
                    visible_online=res_dict.get("visible_online", False),
                    visibility_only=vis_only,
                    is_ordering_enabled=ord_enabled,
                    operating_hours=[make_serializable(h) for h in hours_list],
                    delivery_options=[make_serializable(d) for d in delivery_list],
                    announcements=[]
                )
                await ReadDbShopService(payload=mongo_payload).create()
            except Exception as e:
                ic(f"Failed to sync shop to MongoDB: {e}")

            # Auto-initialize 14-day Basic trial subscription for newly created shop
            try:
                from infras.primary_db.models.subscription_model import ShopSubscriptions
                from datetime import datetime, timedelta, timezone
                
                trial_end = signup_anchor + timedelta(days=14)
                init_status = "active" if (is_dev or is_exempt) else ("expired" if now_utc > trial_end else "trialing")
                
                new_sub = ShopSubscriptions(
                    id=generate_uuid(),
                    shop_id=shop_id,
                    user_id=user_id,
                    plan_id="pro" if is_exempt else "basic",
                    plan_name="Pro Plan (Exempt)" if is_exempt else "Basic",
                    billing_cycle="monthly",
                    status=init_status,
                    trial_started_at=signup_anchor,
                    trial_ends_at=trial_end,
                    current_period_start=signup_anchor,
                    current_period_end=trial_end,
                    max_locations=999999 if (is_dev or is_exempt) else 1,
                    max_users=999999 if (is_dev or is_exempt) else 2,
                    max_skus=999999 if (is_dev or is_exempt) else 500,
                    max_digital_stores=999999 if (is_dev or is_exempt) else 1,
                    is_verified_badge=bool(is_dev or is_exempt),
                    base_price=0.0,
                    total_price=0.0,
                    addons=[]
                )
                self.session.add(new_sub)
                await self.session.commit()
                ic(f"[SUBSCRIPTION] Activated 14-day Basic trial for shop {shop_id} until {trial_end.isoformat()}")

                # Sync trial state to MongoDB for instant cross-service queries
                try:
                    from infras.read_db.main import MONGO_CLIENT
                    sub_doc = {
                        "shop_id": shop_id,
                        "status": "trialing",
                        "is_expired": False,
                        "plan_id": "basic",
                        "plan_name": "Basic",
                        "limits": {
                            "max_locations": 1,
                            "max_users": 2,
                            "max_skus": 500,
                            "max_digital_stores": 1,
                            "is_verified_badge": False
                        },
                        "trial_ends_at": trial_end.isoformat(),
                        "current_period_end": trial_end.isoformat(),
                        "updated_at": now_utc
                    }
                    await MONGO_CLIENT["ShopEmpDb"]["ShopSubscriptionsCollection"].update_one(
                        {"shop_id": shop_id},
                        {"$set": sub_doc},
                        upsert=True
                    )
                    await MONGO_CLIENT["ShopEmpServiceDb"]["shop_subscriptions"].update_one(
                        {"shop_id": shop_id},
                        {"$set": sub_doc},
                        upsert=True
                    )
                except Exception as mongo_sub_err:
                    ic(f"Error syncing initial trial to Mongo: {mongo_sub_err}")
            except Exception as trial_err:
                ic(f"Error auto-initializing trial subscription: {trial_err}")

            # Emit "Shop Created" event to RabbitMQ
            try:
                from messaging.main import RabbitMQMessagingConfig
                from aio_pika import ExchangeType
                rabbitmq_msg_obj = RabbitMQMessagingConfig()
                await rabbitmq_msg_obj.create_exchange(name="activity_logs.exchange", exchange_type=ExchangeType.TOPIC)
                
                payload = {
                    "shop_id": shop_id,
                    "categories": res_dict.get("categories") or [],
                    **get_activity_log_user_info(),
                    "service": "Shop",
                    "action": "CREATE",
                    "entity_type": "Shop",
                    "entity_id": shop_id,
                    "description": f"Created new shop: {data.name}",
                    "changes": []
                }
                
                headers = {
                    "routing_key": "utility.service.routing.key",
                    "exchange_name": "utility.service.exchange",
                    "entity_name": "init_defaults",
                    "service_name": "UTILITY",
                    "saga_id": "None",
                    "reply_key": "None",
                    "reply_exchange": "None",
                    "reply_entity_name": "None",
                    "body": payload
                }
                
                await rabbitmq_msg_obj.publish_event(
                    routing_key="utility.service.routing.key",
                    exchange_name="utility.service.exchange",
                    payload=payload,
                    headers=headers
                )
            except Exception as msg_err:
                ic(f"Failed to publish shop created event: {msg_err}")

            try:
                from integrations.utility_service import init_shop_defaults_http
                await init_shop_defaults_http(shop_id=shop_id, categories=res_dict.get("categories") or [])
            except Exception as sync_http_err:
                ic(f"Failed to trigger direct init_shop_defaults_http on create: {sync_http_err}")

            return res_dict
        return res
        
    
    @staticmethod
    def _extract_vacation_state(additional_infos: Any) -> tuple[bool, str]:
        info = additional_infos if isinstance(additional_infos, dict) else {}
        vac_infos = info.get("vacation_infos") if isinstance(info.get("vacation_infos"), dict) else {}
        if isinstance(info.get("vacation_mode"), bool):
            enabled = info["vacation_mode"]
        else:
            enabled = vac_infos.get("enabled") is True
        msg = str(info.get("vacation_message") or vac_infos.get("message") or "").strip()
        return enabled, msg

    async def _notify_shop_followers(
        self,
        *,
        shop_id: str,
        title_template: str,
        message: str,
        notif_type: str = "info",
        shop_name_override: Optional[str] = None,
        extra_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            followers = await self.get_shop_followers(shop_id=shop_id)
            if not followers:
                return
            shop_name = shop_name_override
            if not shop_name:
                shop = await self.shop_repo_obj.get_shop_with_relations(shop_id=shop_id)
                shop_name = (shop or {}).get("name") or "A shop you follow"
            title = title_template.format(shop_name=shop_name)
            meta = {"shop_id": shop_id, "shop_name": shop_name, "audience": "customer", **(extra_meta or {})}
            from integrations.notification_service import send_notification
            await send_notification(
                title=title,
                message=message,
                notif_type=notif_type,
                user_ids=followers,
                target_type="particular",
                additional_metadata=meta,
            )
        except Exception as e:
            ic(f"Failed notifying followers for shop {shop_id}: {e}")

    async def update(self, data:UpdateShopSchema, user_id:str)-> dict | None:
        ic("Update service started")
        
        # Only validate hours and delivery when explicitly setting visible_online=True
        is_turning_online = data.visible_online is True
        if is_turning_online:
            payload_hours_count = len(data.operating_hours) if data.operating_hours else 0
            db_hours_count = await self.shop_repo_obj.count_operating_hours(data.id) if payload_hours_count == 0 else 0

            payload_delivery_count = len(data.delivery_options) if data.delivery_options else 0
            db_delivery_count = await self.shop_repo_obj.count_delivery_options(data.id) if payload_delivery_count == 0 else 0

            need_hours_restore = payload_hours_count == 0 and db_hours_count == 0
            need_delivery_restore = payload_delivery_count == 0 and db_delivery_count == 0
            if need_hours_restore or need_delivery_restore:
                restored_hours, restored_delivery = await self._restore_relations_from_mongo_if_empty(
                    shop_id=data.id,
                    need_hours=need_hours_restore,
                    need_delivery=need_delivery_restore,
                )
                db_hours_count += len(restored_hours)
                db_delivery_count += len(restored_delivery)

            total_hours = payload_hours_count + db_hours_count
            total_delivery = payload_delivery_count + db_delivery_count

            if total_hours == 0 or total_delivery == 0:
                raise HTTPException(
                    status_code=400,
                    detail="Shop operating hours and delivery are mandatory when shop is visible online. Please add them first."
                )

        # Capture previous shop state before updating (needed for additional_infos merge & vacation notification)
        existing_shop = await self.shop_repo_obj.get_shop_with_relations(data.id)
        old_add_infos = (existing_shop.get("additional_infos") if existing_shop else {}) or {}
        old_vac_enabled, old_vac_msg = self._extract_vacation_state(old_add_infos)

        db_payload = data.model_dump(mode="json", exclude={"operating_hours", "delivery_options", "visibility_only", "is_ordering_enabled"}, exclude_unset=True, exclude_none=True)
        
        # Handle visibility_only, is_ordering_enabled, and additional_infos merging
        if data.visibility_only is not None or data.is_ordering_enabled is not None or "additional_infos" in db_payload:
            existing_add = dict(old_add_infos)
            if "additional_infos" in db_payload and isinstance(db_payload["additional_infos"], dict):
                existing_add.update(db_payload["additional_infos"])
            ret_p = existing_add.get("return_policy") or existing_add.pop("refund_policy", None)
            if ret_p:
                existing_add["return_policy"] = ret_p
            existing_add.pop("refund_policy", None)
            if data.visibility_only is not None:
                existing_add["visibility_only"] = data.visibility_only
                if data.visibility_only:
                    existing_add["is_ordering_enabled"] = False
            if data.is_ordering_enabled is not None and not existing_add.get("visibility_only"):
                existing_add["is_ordering_enabled"] = data.is_ordering_enabled
            db_payload["additional_infos"] = existing_add

        data_toupdate=UpdateShopDbSchema(**db_payload, user_id=user_id)
        ic(data_toupdate)
        res=await self.shop_repo_obj.update(data=data_toupdate)
        if res:
            res_dict = dict(res)
            cats = res_dict.get('categories', [])
            res_dict['category'] = cats[0] if cats else ''
            add_infos = dict(res_dict.get('additional_infos') or {})
            ret_p = add_infos.get("return_policy") or add_infos.pop("refund_policy", None)
            if ret_p:
                add_infos["return_policy"] = ret_p
            add_infos.pop("refund_policy", None)
            res_dict['additional_infos'] = add_infos
            res_dict['return_policy'] = ret_p
            res_dict['visibility_only'] = add_infos.get('visibility_only', False)
            res_dict['is_ordering_enabled'] = add_infos.get('is_ordering_enabled', not res_dict['visibility_only'])
            res_dict['image_urls'] = []

            hours_list = []
            if data.operating_hours is not None and len(data.operating_hours) > 0:
                await self.session.execute(delete(ShopOperatingHours).where(ShopOperatingHours.shop_id == data.id))
                for hr in data.operating_hours:
                    h_res = await self.shop_repo_obj.add_operating_hours(shop_id=data.id, data=hr)
                    if h_res:
                        hours_list.append(dict(h_res))
            delivery_list = []
            if data.delivery_options is not None and len(data.delivery_options) > 0:
                await self.session.execute(delete(ShopDelivery).where(ShopDelivery.shop_id == data.id))
                for deliv in data.delivery_options:
                    d_res = await self.shop_repo_obj.add_delivery_options(shop_id=data.id, data=deliv)
                    if d_res:
                        delivery_list.append(dict(d_res))

            await self._commit_if_in_transaction()

            # Sync to MongoDB
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                from infras.read_db.models.shop_model import ReadDbShopUpdateModel

                def make_serializable(item):
                    if not item:
                        return item
                    new_item = dict(item)
                    for k, v in new_item.items():
                        if hasattr(v, 'isoformat'):
                            new_item[k] = v.isoformat()
                        elif hasattr(v, 'strftime'):
                            new_item[k] = str(v)
                    return new_item

                mongo_update = ReadDbShopUpdateModel(
                    name=res_dict.get("name"),
                    description=res_dict.get("description"),
                    tagline=res_dict.get("tagline"),
                    categories=res_dict.get("categories"),
                    business_infos=res_dict.get("business_infos"),
                    address=res_dict.get("address"),
                    banner_url=res_dict.get("banner_url"),
                    logo_url=res_dict.get("logo_url"),
                    additional_infos=add_infos,
                    return_policy=ret_p,
                    visible_online=res_dict.get("visible_online"),
                    visibility_only=res_dict.get("visibility_only"),
                    is_ordering_enabled=res_dict.get("is_ordering_enabled")
                )
                await ReadDbShopService(
                    payload=mongo_update,
                    conditions={"id": data.id}
                ).update()

                if data.operating_hours is not None and len(data.operating_hours) > 0:
                    await ReadDbShopService().set_operating_hours(
                        shop_id=data.id,
                        hours_list=[make_serializable(hr) for hr in hours_list]
                    )
                if data.delivery_options is not None and len(data.delivery_options) > 0:
                    await ReadDbShopService().set_delivery_options(
                        shop_id=data.id,
                        delivery_list=[make_serializable(dl) for dl in delivery_list]
                    )
            except Exception as e:
                ic(f"Failed to sync shop update to MongoDB: {e}")

            new_vac_enabled, new_vac_msg = self._extract_vacation_state(add_infos)
            if new_vac_enabled != old_vac_enabled or (new_vac_enabled and new_vac_msg and new_vac_msg != old_vac_msg):
                shop_name = res_dict.get("name") or (existing_shop or {}).get("name") or "A shop you follow"
                if new_vac_enabled:
                    vac_message = new_vac_msg or f"{shop_name} is temporarily in vacation mode and paused accepting online orders."
                    await self._notify_shop_followers(
                        shop_id=data.id,
                        title_template="{shop_name} is on Vacation",
                        message=vac_message,
                        notif_type="warning",
                        shop_name_override=shop_name,
                        extra_meta={"event_type": "SHOP_VACATION_MODE", "vacation_mode": True},
                    )
                else:
                    await self._notify_shop_followers(
                        shop_id=data.id,
                        title_template="{shop_name} is Back Open!",
                        message=f"{shop_name} has ended vacation mode and is accepting online orders again.",
                        notif_type="success",
                        shop_name_override=shop_name,
                        extra_meta={"event_type": "SHOP_VACATION_MODE", "vacation_mode": False},
                    )

            # Sync product categories if shop categories were updated
            if data.categories is not None:
                try:
                    import asyncio
                    from integrations.utility_service import sync_shop_categories
                    cats_to_sync = res_dict.get("categories") or []
                    asyncio.create_task(sync_shop_categories(shop_id=data.id, categories=cats_to_sync))
                except Exception as cat_err:
                    ic(f"Failed to trigger sync_shop_categories on shop update: {cat_err}")

            full_shop = await self.shop_repo_obj.get_shop_with_relations(shop_id=data.id)
            return full_shop if full_shop else res_dict
        return res

    async def request_deletion(self, shop_id: str, user_id: str, user_email: Optional[str] = None) -> dict:
        # 1. Fetch shop by ID and verify existence
        shop = await self.shop_repo_obj.getby_id(GetShopByIdSchema(shop_id=shop_id))
        if not shop:
            raise HTTPException(status_code=404, detail="Shop not found or already deleted")
        
        # 2. Check ownership
        if shop.get("user_id") != user_id:
            raise HTTPException(status_code=403, detail="Only the registered shop owner can initiate shop deletion.")

        shop_name = shop.get("name") or "Your Shop"

        # 3. Resolve owner's email address
        recipient_email = user_email
        owner_name = "Store Owner"

        if not recipient_email:
            try:
                from integrations.auth_service import get_user_by_id
                auth_user = await get_user_by_id(user_id)
                if auth_user:
                    recipient_email = auth_user.get("email")
                    owner_name = auth_user.get("name") or auth_user.get("username") or owner_name
            except Exception as e:
                ic(f"Auth service email lookup failed: {e}")

        if not recipient_email:
            # Fallback to shop contact email
            b_infos = shop.get("business_infos") or {}
            if isinstance(b_infos, dict) and b_infos.get("email"):
                recipient_email = b_infos.get("email")
            
            if not recipient_email:
                add_infos = shop.get("additional_infos") or {}
                if isinstance(add_infos, dict):
                    emails = add_infos.get("emails", [])
                    if emails and len(emails) > 0:
                        recipient_email = emails[0]

        if not recipient_email:
            raise HTTPException(
                status_code=400,
                detail="No registered email address found for this shop owner to send the verification code. Please update your shop email in Settings first."
            )

        # 4. Generate 6-digit OTP
        from core.utils.otp_manager import generate_deletion_otp, store_deletion_otp
        otp = generate_deletion_otp()

        # 5. Store in Redis/fallback with 10-minute expiry
        await store_deletion_otp(shop_id=shop_id, otp=otp, email=recipient_email, expiry_seconds=600)

        # 6. Dispatch email via send_shop_deletion_otp_email
        from core.utils.email_sender import send_shop_deletion_otp_email
        sent = await send_shop_deletion_otp_email(
            email=recipient_email,
            shop_name=shop_name,
            otp=otp,
            user_name=owner_name,
            shop_id=shop_id
        )

        masked = mask_email(recipient_email)
        if not sent:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to dispatch verification code to {masked}. Please check email/SMTP configuration."
            )

        return {
            "success": True,
            "msg": f"Verification code sent to {masked}. Code is valid for 10 minutes.",
            "shop_id": shop_id,
            "masked_email": masked,
            "expires_in_seconds": 600
        }

    async def confirm_deletion(self, shop_id: str, user_id: str, otp: str, reason: Optional[str] = None) -> dict:
        # 1. Verify OTP
        from core.utils.otp_manager import verify_deletion_otp
        is_valid, msg = await verify_deletion_otp(shop_id=shop_id, submitted_otp=otp)
        if not is_valid:
            raise HTTPException(status_code=400, detail=msg)

        # 2. Perform soft delete (pass otp=None since it was already verified and consumed above)
        del_data = DeleteShopSchema(shop_id=shop_id, otp=None, reason=reason)
        res = await self.delete(data=del_data, user_id=user_id)
        if not res:
            raise HTTPException(status_code=404, detail="Shop could not be deleted or is already deleted.")

        return {
            "success": True,
            "msg": "Shop has been soft-deleted. Storefront and digital store unpublished. 180-day statutory log preservation escrow activated.",
            "shop_id": shop_id,
            "is_deleted": True,
            "deleted_at": res.get("deleted_at") if isinstance(res, dict) else None
        }

    async def delete(self, data: DeleteShopSchema, user_id: str) -> dict | None:
        # If OTP is provided, verify it first
        if data.otp:
            from core.utils.otp_manager import verify_deletion_otp
            is_valid, msg = await verify_deletion_otp(shop_id=data.shop_id, submitted_otp=data.otp)
            if not is_valid:
                raise HTTPException(status_code=400, detail=msg)

        data_todel = DeleteShopDbSchema(
            shop_id=data.shop_id,
            user_id=user_id,
            reason=data.reason
        )
        res = await self.shop_repo_obj.delete(data=data_todel)
        if res:
            # Sync soft deletion to MongoDB read_db
            try:
                from infras.read_db.main import SHOPS_COLLECTION
                await SHOPS_COLLECTION.update_one(
                    {"id": data.shop_id},
                    {
                        "$set": {
                            "is_deleted": True,
                            "visible_online": False,
                            "visibility_only": True,
                            "is_ordering_enabled": False,
                            "deleted_at": str(res.get("deleted_at")) if isinstance(res, dict) and res.get("deleted_at") else None
                        }
                    }
                )
                ic(f"Synced shop soft-deletion to MongoDB for shop {data.shop_id}")
            except Exception as e:
                ic(f"Failed to sync shop deletion to MongoDB: {e}")

            # Cancel active subscriptions
            try:
                from infras.primary_db.services.subscription_service import SubscriptionService
                await SubscriptionService(session=self.session).cancel_subscription(shop_id=data.shop_id)
                ic(f"Cancelled subscription for soft-deleted shop {data.shop_id}")
            except Exception as e:
                ic(f"Subscription cancellation note on shop delete: {e}")

            # Invalidate cached role
            try:
                from core.permissions.role_checker import invalidate_user_role_cache
                invalidate_user_role_cache(user_id=user_id, shop_id=data.shop_id)
            except Exception:
                pass

        return res


    

    async def complete_initial_stock_import(self, shop_id: str) -> dict | None:
        res = await self.shop_repo_obj.complete_initial_stock_import(shop_id=shop_id)
        if res:
            res_dict = dict(res)
            # Sync to MongoDB
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                read_service = ReadDbShopService(payload=None, conditions={"id": shop_id})
                existing_doc = await read_service.get_one(queries={"id": shop_id})
                if existing_doc:
                    add_infos = existing_doc.get("additional_infos") or {}
                    add_infos["initial_stock_imported"] = True
                    await read_service.base_Repo_obj.update(
                        data={"additional_infos": add_infos},
                        conditions={"id": shop_id}
                    )
            except Exception as e:
                ic(f"Failed to sync complete_initial_stock_import to MongoDB: {e}")

            add_infos = res_dict.get('additional_infos') or {}
            res_dict['initial_stock_imported'] = True
            return res_dict
        return None

    async def get(self,data:GetAllShopsSchema)-> List[dict] | list:
        try:
            from infras.read_db.services.shop_service import ReadDbShopService
            read_service = ReadDbShopService(payload=None, conditions={})
            res = await read_service.get(query=data.query, limit=data.limit, offset=data.offset, visible_online=data.visible_online)
        except Exception as e:
            ic(f"Failed to fetch shops from MongoDB: {e}")
            res = None

        if not res:
            res=await self.shop_repo_obj.get(data=data)
            res = [dict(r) for r in res]
            for r in res:
                cats = r.get('categories', [])
                r['category'] = cats[0] if cats else ''
                r['datas'] = r.pop('additional_infos', {}) or {}
                r['image_urls'] = []
        return res
    

    async def getby_id(self,data:GetShopByIdSchema)-> dict | None:
        try:
            from infras.read_db.services.shop_service import ReadDbShopService
            read_service = ReadDbShopService(payload=None, conditions={"id": data.shop_id})
            res = await read_service.get_one(queries={"id": data.shop_id, "is_deleted": {"$ne": True}})
        except Exception as e:
            ic(f"Failed to fetch shop from MongoDB: {e}")
            res = None

        if not res:
            res=await self.shop_repo_obj.get_shop_with_relations(shop_id=data.shop_id)
            if not res:
                res=await self.shop_repo_obj.getby_id(data=data)
                if res:
                    res = dict(res)
                    cats = res.get('categories', [])
                    res['category'] = cats[0] if cats else ''
                    res['datas'] = res.pop('additional_infos', {}) or {}
                    res['image_urls'] = []
        if res and res.get("is_deleted"):
            return None
        if res:
            # If Mongo doc is missing operating_hours or delivery_options, fallback to Postgres
            if not res.get("operating_hours") or not res.get("delivery_options"):
                pg_shop = await self.shop_repo_obj.get_shop_with_relations(shop_id=data.shop_id)
                if pg_shop:
                    if not res.get("operating_hours") and pg_shop.get("operating_hours"):
                        res["operating_hours"] = pg_shop.get("operating_hours")
                    if not res.get("delivery_options") and pg_shop.get("delivery_options"):
                        res["delivery_options"] = pg_shop.get("delivery_options")

            add_infos = res.get('additional_infos') or res.get('datas') or {}
            vis_only = res.get('visibility_only', add_infos.get('visibility_only', False))
            res['visibility_only'] = bool(vis_only)
            res['is_ordering_enabled'] = bool(res.get('is_ordering_enabled', add_infos.get('is_ordering_enabled', not vis_only)))
            res['initial_stock_imported'] = bool(add_infos.get('initial_stock_imported', False))
            if vis_only:
                res['is_ordering_enabled'] = False
            hours = res.get("operating_hours") or []
            deliv = res.get("delivery_options") or []
            vis_online = bool(res.get("visible_online", False))
            has_hours = len(hours) > 0
            has_deliv = len(deliv) > 0
            res['has_operating_hours'] = has_hours
            res['has_delivery_options'] = has_deliv
            res['is_digital_store_configured'] = bool(has_hours or has_deliv or vis_online)
            res['can_show_digital_store_dashboard'] = bool(has_hours or has_deliv or vis_online)
        return res
    
    
    async def getby_userid(self,data:GetShopByUserIdSchema)-> List[dict] | list:
        try:
            from infras.read_db.services.shop_service import ReadDbShopService
            from infras.read_db.services.employee_service import ReadDbEmployeeService
            
            read_service = ReadDbShopService(payload=None, conditions={})
            owned_shops = await read_service.getby_queries(queries={"user_id": data.user_id, "is_deleted": {"$ne": True}}) or []
            
            emp_read_service = ReadDbEmployeeService(payload=None, conditions={})
            employees = await emp_read_service.getby_queries(queries={"user_id": data.user_id, "accepted": True}) or []
            emp_shop_ids = [emp.get("shop_id") for emp in employees if emp.get("shop_id")]
            
            emp_shops = []
            if emp_shop_ids:
                emp_shops = await read_service.getby_queries(queries={"id": {"$in": emp_shop_ids}, "is_deleted": {"$ne": True}}) or []
                
            res_dict = {
                shop.get("id"): shop
                for shop in owned_shops + emp_shops
                if shop.get("id") and not shop.get("is_deleted")
            }
            res = list(res_dict.values())
            if not res and not owned_shops and not employees:
                res = None
        except Exception as e:
            ic(f"Failed to fetch shops from MongoDB: {e}")
            res = None

        if not res:
            res=await self.shop_repo_obj.getby_userid(data=data)
            if res:
                res = [dict(r) for r in res]
                for r in res:
                    cats = r.get('categories', [])
                    r['category'] = cats[0] if cats else ''
                    r['datas'] = r.get('additional_infos', {}) or {}
                    r['image_urls'] = []
        if res:
            for r in res:
                add_infos = r.get('additional_infos') or r.get('datas') or {}
                vis_only = r.get('visibility_only', add_infos.get('visibility_only', False))
                r['visibility_only'] = bool(vis_only)
                r['is_ordering_enabled'] = bool(r.get('is_ordering_enabled', add_infos.get('is_ordering_enabled', not vis_only)))
                r['initial_stock_imported'] = bool(add_infos.get('initial_stock_imported', False))
                if vis_only:
                    r['is_ordering_enabled'] = False
                hours = r.get("operating_hours") or []
                deliv = r.get("delivery_options") or []
                vis_online = bool(r.get("visible_online", False))
                has_hours = len(hours) > 0
                has_deliv = len(deliv) > 0
                r['has_operating_hours'] = has_hours
                r['has_delivery_options'] = has_deliv
                r['is_digital_store_configured'] = bool(has_hours or has_deliv or vis_online)
                r['can_show_digital_store_dashboard'] = bool(has_hours or has_deliv or vis_online)
        return res

    async def get_bulk_by_ids(self, data: GetBulkShopsByIdSchema) -> List[dict]:
        try:
            from infras.read_db.services.shop_service import ReadDbShopService
            read_service = ReadDbShopService(payload=None, conditions={})
            res = await read_service.getby_queries(queries={"id": {"$in": data.shop_ids}})
        except Exception as e:
            ic(f"Failed to fetch bulk shops from MongoDB: {e}")
            res = None

        if not res:
            res = await self.shop_repo_obj.get_bulk_shops_by_id(shop_ids=data.shop_ids, timezone_val=data.timezone.value)
            res = [dict(r) for r in res]
            for r in res:
                cats = r.get('categories', [])
                r['category'] = cats[0] if cats else ''
                r['datas'] = r.pop('additional_infos', {}) or {}
                r['image_urls'] = []
        return res
    
    async def verify_shop(self,data:VerifyShoSchema)-> bool:
        res=await self.shop_repo_obj.verify_shop(data=data)
        return res
    

    async def search(self, data:GetAllShopsSchema):
        res=await self.shop_repo_obj.search(data=data)
        return res

    # --- Operating Hours Service ---
    async def add_operating_hours(self, shop_id: str, data: CreateOperatingHoursSchema) -> dict | None:
        res = await self.shop_repo_obj.add_operating_hours(shop_id=shop_id, data=data)
        if res:
            await self._commit_if_in_transaction()
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                await ReadDbShopService().add_operating_hours(shop_id=shop_id, hours=self._make_serializable(res))
            except Exception as e:
                ic(f"Failed to sync operating hours to MongoDB: {e}")
        return res

    async def get_operating_hours(self, shop_id: str) -> List[dict]:
        res = await self.shop_repo_obj.get_operating_hours(shop_id=shop_id)
        if not res:
            restored_hours, _ = await self._restore_relations_from_mongo_if_empty(
                shop_id=shop_id, need_hours=True, need_delivery=False
            )
            if restored_hours:
                res = await self.shop_repo_obj.get_operating_hours(shop_id=shop_id)
        return res

    async def update_operating_hours(self, hours_id: int, data: UpdateOperatingHoursSchema) -> dict | None:
        res = await self.shop_repo_obj.update_operating_hours(hours_id=hours_id, data=data)
        if res:
            await self._commit_if_in_transaction()
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                await ReadDbShopService().update_operating_hours(hours_id=hours_id, hours=self._make_serializable(res))
            except Exception as e:
                ic(f"Failed to sync operating hours update to MongoDB: {e}")
        return res

    async def delete_operating_hours(self, hours_id: int) -> dict | None:
        shop_id = await self.shop_repo_obj.get_shop_id_by_operating_hours_id(hours_id)
        if shop_id:
            is_online = await self.shop_repo_obj.is_shop_visible_online(shop_id)
            if is_online:
                count = await self.shop_repo_obj.count_operating_hours(shop_id)
                if count <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot delete the last operating hour. Shop is visible online and operating hours are mandatory."
                    )
        res = await self.shop_repo_obj.delete_operating_hours(hours_id=hours_id)
        if res:
            await self._commit_if_in_transaction()
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                await ReadDbShopService().delete_operating_hours(hours_id=hours_id)
            except Exception as e:
                ic(f"Failed to sync operating hours deletion to MongoDB: {e}")
        return res

    # --- Delivery Options Service ---
    async def add_delivery_options(self, shop_id: str, data: CreateDeliverySchema) -> dict | None:
        res = await self.shop_repo_obj.add_delivery_options(shop_id=shop_id, data=data)
        if res:
            await self._commit_if_in_transaction()
            await self._sync_delivery_options_to_mongo(shop_id=shop_id)
        return res

    async def get_delivery_options(self, shop_id: str, latitude: Optional[float] = None, longitude: Optional[float] = None, user_id: Optional[str] = None) -> List[dict]:
        res = await self.shop_repo_obj.get_delivery_options(shop_id=shop_id)
        if not res:
            _, restored_delivery = await self._restore_relations_from_mongo_if_empty(
                shop_id=shop_id, need_hours=False, need_delivery=True
            )
            if restored_delivery:
                res = await self.shop_repo_obj.get_delivery_options(shop_id=shop_id)
        if not res:
            return res

        if latitude is None and longitude is None:
            return res

        user_lat = latitude
        user_lon = longitude

        # If coordinates not passed in query params, resolve from user_id's default address
        if (user_lat is None or user_lon is None) and user_id:
            try:
                import os
                from motor.motor_asyncio import AsyncIOMotorClient
                mongo_url = os.getenv("MONGODB_URL", "mongodb://localhost:27017")
                client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=1000)
                db = client["DigitalStoreUserServiceDb"]
                user_doc = await db.users.find_one({"user_id": user_id})
                if user_doc and user_doc.get("addresses"):
                    addresses = user_doc.get("addresses") or []
                    addr = next((a for a in addresses if a.get("is_default")), addresses[0] if addresses else None)
                    if addr:
                        user_lat = addr.get("latitude")
                        user_lon = addr.get("longitude")
            except Exception as e:
                ic(f"Failed to resolve user coordinates from user_id: {e}")

        if user_lat is None or user_lon is None:
            return res

        try:
            shop_dict = await self.shop_repo_obj.get_shop_with_relations(shop_id=shop_id)
            if not shop_dict:
                return res

            address = shop_dict.get("address") or {}
            shop_lat_raw = address.get("latitude") if address.get("latitude") is not None else address.get("lat")
            shop_lon_raw = address.get("longitude") if address.get("longitude") is not None else address.get("lng")
            if shop_lat_raw is None or shop_lon_raw is None:
                return res

            user_lat = float(user_lat)
            user_lon = float(user_lon)
            shop_lat = float(shop_lat_raw)
            shop_lon = float(shop_lon_raw)

            def haversine(lat1, lon1, lat2, lon2):
                R = 6371.0
                dlat = math.radians(lat2 - lat1)
                dlon = math.radians(lon2 - lon1)
                a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
                c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
                return R * c

            dist = haversine(user_lat, user_lon, shop_lat, shop_lon)

            default_radius_map = {
                "PICKUP_ONLY": 25.0,
                "INSTANT": 25.0,
                "STANDARD": 300.0,
                "NATIONWIDE": float('inf')
            }

            pickup_opt = None
            instant_opt = None
            standard_opt = None
            nationwide_opt = None

            for d in res:
                if not d or d.get("enabled") is False:
                    continue
                raw_type = (d.get("type") or "").upper()
                if raw_type == "PICKUP_ONLY":
                    pickup_opt = d
                elif raw_type in ("INSTANT", "EXPRESS"):
                    instant_opt = d
                elif raw_type in ("STANDARD", "NORMAL"):
                    standard_opt = d
                elif raw_type in ("NATIONWIDE", "SAME_DAY"):
                    nationwide_opt = d

            def is_covered(opt, default_r):
                if not opt:
                    return False
                if default_r == float('inf'):
                    return True
                configured_r = None
                raw_r = opt.get("radius")
                if raw_r is not None:
                    try:
                        r = float(raw_r)
                        if r > 0:
                            configured_r = r
                    except (ValueError, TypeError):
                        pass
                max_r = configured_r if configured_r is not None else default_r
                return dist <= max_r

            pickup_covered = is_covered(pickup_opt, default_radius_map.get("PICKUP_ONLY", 25.0))
            instant_covered = is_covered(instant_opt, default_radius_map.get("INSTANT", 25.0))
            standard_covered = is_covered(standard_opt, default_radius_map.get("STANDARD", 300.0))
            nationwide_covered = is_covered(nationwide_opt, float('inf'))

            acceptable_options = []
            if pickup_covered and pickup_opt:
                acceptable_options.append(pickup_opt)

            # Proximity hierarchy:
            # 1. If near & covered by Instant: ONLY Instant home delivery is accepted (Standard/Nationwide suppressed)
            # 2. Else if covered by Standard: Standard home delivery
            # 3. Else if covered by Nationwide: Nationwide delivery
            if instant_covered and instant_opt:
                acceptable_options.append(instant_opt)
            elif standard_covered and standard_opt:
                acceptable_options.append(standard_opt)
            elif nationwide_covered and nationwide_opt:
                acceptable_options.append(nationwide_opt)

            return acceptable_options
        except Exception as e:
            ic(f"Error filtering delivery options by location: {e}")
            return res

    async def update_delivery_options(self, delivery_id: int, data: UpdateDeliverySchema) -> dict | None:
        res = await self.shop_repo_obj.update_delivery_options(delivery_id=delivery_id, data=data)
        if res:
            await self._commit_if_in_transaction()
            shop_id = res.get("shop_id")
            if shop_id:
                await self._sync_delivery_options_to_mongo(shop_id=shop_id)
        return res

    async def delete_delivery_options(self, delivery_id: int) -> dict | None:
        shop_id = await self.shop_repo_obj.get_shop_id_by_delivery_id(delivery_id)
        if shop_id:
            is_online = await self.shop_repo_obj.is_shop_visible_online(shop_id)
            if is_online:
                count = await self.shop_repo_obj.count_delivery_options(shop_id)
                if count <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot delete the last delivery option. Shop is visible online and delivery options are mandatory."
                    )
        res = await self.shop_repo_obj.delete_delivery_options(delivery_id=delivery_id)
        if res:
            await self._commit_if_in_transaction()
            target_shop_id = shop_id or res.get("shop_id")
            if target_shop_id:
                await self._sync_delivery_options_to_mongo(shop_id=target_shop_id)
        return res

    # --- Announcements Service ---
    async def add_announcement(self, shop_id: str, data: CreateAnnouncementSchema) -> dict | None:
        res = await self.shop_repo_obj.add_announcement(shop_id=shop_id, data=data)
        if res:
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                def make_serializable(item):
                    if not item:
                        return item
                    new_item = dict(item)
                    for k, v in new_item.items():
                        if hasattr(v, 'isoformat'):
                            new_item[k] = v.isoformat()
                        elif hasattr(v, 'strftime'):
                            new_item[k] = str(v)
                    return new_item
                await ReadDbShopService().add_announcement(shop_id=shop_id, announcement=make_serializable(res))
            except Exception as e:
                ic(f"Failed to sync announcement to MongoDB: {e}")

            status_val = str(getattr(res.get("status"), "value", res.get("status")) or "").upper()
            if status_val == "PUBLISHED":
                type_val = str(getattr(res.get("type"), "value", res.get("type")) or "ANNOUNCEMENT").upper()
                type_label = "Offer" if type_val == "OFFER" else ("Update" if type_val == "UPDATES" else "Announcement")
                await self._notify_shop_followers(
                    shop_id=shop_id,
                    title_template=f"{{shop_name}}: New {type_label}",
                    message=str(res.get("message") or "").strip(),
                    notif_type="announcement",
                    extra_meta={
                        "event_type": "SHOP_ANNOUNCEMENT",
                        "announcement_id": str(res.get("id") or ""),
                        "announcement_type": type_val,
                    },
                )
        return res

    async def get_announcements(self, shop_id: str) -> List[dict]:
        res = await self.shop_repo_obj.get_announcements(shop_id=shop_id)
        return res

    async def update_announcement(self,data: UpdateAnnouncementSchema,shop_id:str) -> dict | None:
        res = await self.shop_repo_obj.update_announcement(data=data,shop_id=shop_id)
        if res:
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                def make_serializable(item):
                    if not item:
                        return item
                    new_item = dict(item)
                    for k, v in new_item.items():
                        if hasattr(v, 'isoformat'):
                            new_item[k] = v.isoformat()
                        elif hasattr(v, 'strftime'):
                            new_item[k] = str(v)
                    return new_item
                await ReadDbShopService().update_announcement(announcement_id=data.id, announcement=make_serializable(res))
            except Exception as e:
                ic(f"Failed to sync announcement update to MongoDB: {e}")

            status_val = str(getattr(res.get("status"), "value", res.get("status")) or "").upper()
            if status_val == "PUBLISHED":
                type_val = str(getattr(res.get("type"), "value", res.get("type")) or "ANNOUNCEMENT").upper()
                type_label = "Offer" if type_val == "OFFER" else ("Update" if type_val == "UPDATES" else "Announcement")
                await self._notify_shop_followers(
                    shop_id=shop_id,
                    title_template=f"{{shop_name}}: {type_label} Updated",
                    message=str(res.get("message") or "").strip(),
                    notif_type="announcement",
                    extra_meta={
                        "event_type": "SHOP_ANNOUNCEMENT",
                        "announcement_id": str(res.get("id") or ""),
                        "announcement_type": type_val,
                    },
                )
        return res

    async def delete_announcement(self, announcement_id: int,shop_id:str) -> dict | None:
        res = await self.shop_repo_obj.delete_announcement(announcement_id=announcement_id,shop_id=shop_id)
        if res:
            try:
                from infras.read_db.services.shop_service import ReadDbShopService
                await ReadDbShopService().delete_announcement(announcement_id=announcement_id)
            except Exception as e:
                ic(f"Failed to sync announcement deletion to MongoDB: {e}")
        return res

    # --- Shop Followers Service ---
    async def follow_shop(self, data: ShopFollowerSchema) -> dict | None:
        res = await self.shop_repo_obj.follow_shop(shop_id=data.shop_id, user_id=data.user_id)
        return res

    async def unfollow_shop(self, shop_id: str, user_id: str) -> bool:
        res = await self.shop_repo_obj.unfollow_shop(shop_id=shop_id, user_id=user_id)
        return res

    async def get_shop_followers(self, shop_id: str) -> List[str]:
        res = await self.shop_repo_obj.get_shop_followers(shop_id=shop_id) or []
        try:
            from infras.read_db.main import MONGO_CLIENT
            favs_coll = MONGO_CLIENT["DigitalStoreUserServiceDb"]["favourite_shops"]
            cursor = favs_coll.find({"shop_id": shop_id}, {"_id": 0, "user_id": 1})
            mongo_users = await cursor.to_list(length=1000)
            mongo_user_ids = [m["user_id"] for m in mongo_users if "user_id" in m]
            
            combined = list(dict.fromkeys(res + mongo_user_ids))
            return combined
        except Exception as e:
            ic(f"Error checking MongoDB followers: {e}")
            return res

    async def get_user_followed_shops(self, user_id: str) -> List[dict]:
        res = await self.shop_repo_obj.get_user_followed_shops(user_id=user_id)
        return res

    async def get_bulk_by_ids(self, data: GetBulkShopsByIdSchema) -> List[dict]:
        res = await self.shop_repo_obj.get_bulk_shops_by_id(shop_ids=data.shop_ids, timezone_val=data.timezone.value)
        return res

    async def get_geofenced_shops(self, data: GetGeofencedShopsSchema) -> List[dict]:
        try:
            from infras.read_db.services.shop_service import ReadDbShopService
            read_service = ReadDbShopService(payload=None, conditions={})
            shops = await read_service.getby_queries(queries={"visible_online": True})
        except Exception as e:
            ic(f"Failed to fetch geofenced shops from MongoDB: {e}")
            shops = None

        if not shops:
            shops = await self.shop_repo_obj.get_all_online_shops()
            if not shops:
                shops = await self.shop_repo_obj.get_geofenced_shops(data=data)
        
        def haversine(lat1, lon1, lat2, lon2):
            R = 6371.0
            dlat = math.radians(lat2 - lat1)
            dlon = math.radians(lon2 - lon1)
            a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
            c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
            return R * c
            
        default_radius_map = {
            "PICKUP_ONLY": 25.0,
            "DELIVERY": 15.0,
            "INSTANT": 25.0,
            "STANDARD": 300.0,
            "NATIONWIDE": float('inf')
        }
        
        target_deliv_type = (data.delivery_type.value if hasattr(data.delivery_type, "value") else str(data.delivery_type)).upper() if data.delivery_type else None
        
        try:
            user_lat = float(data.latitude)
            user_lon = float(data.longitude)
        except (ValueError, TypeError):
            return []

        filtered_shops = []
        for shop in shops:
            if not shop:
                continue
            
            # Check shop online visibility
            if not shop.get("visible_online"):
                continue

            # Extract shop coordinates safely
            address = shop.get("address") or {}
            shop_lat_raw = address.get("latitude") if address.get("latitude") is not None else address.get("lat")
            shop_lon_raw = address.get("longitude") if address.get("longitude") is not None else address.get("lng")
            
            dist = None
            if shop_lat_raw is not None and shop_lon_raw is not None:
                try:
                    shop_lat = float(shop_lat_raw)
                    shop_lon = float(shop_lon_raw)
                    dist = haversine(user_lat, user_lon, shop_lat, shop_lon)
                except (ValueError, TypeError):
                    dist = None

            delivery_options = shop.get("delivery_options") or []
            pickup_opt = None
            delivery_opt = None
            instant_opt = None
            standard_opt = None
            nationwide_opt = None

            for d in delivery_options:
                if not d or d.get("enabled") is False:
                    continue
                raw_type = (d.get("type") or "").upper()
                if raw_type in ("PICKUP_ONLY", "PICKUP", "STORE_PICKUP"):
                    pickup_opt = d
                elif raw_type == "DELIVERY":
                    delivery_opt = d
                elif raw_type in ("INSTANT", "EXPRESS"):
                    instant_opt = d
                elif raw_type in ("STANDARD", "NORMAL"):
                    standard_opt = d
                elif raw_type in ("NATIONWIDE", "SAME_DAY"):
                    nationwide_opt = d

            if not delivery_opt:
                delivery_opt = instant_opt or standard_opt or nationwide_opt

            def is_covered(opt, default_r):
                if not opt or opt.get("enabled") is False:
                    return False
                if default_r == float('inf'):
                    return True
                if dist is None:
                    return False
                configured_r = None
                raw_r = opt.get("radius")
                if raw_r is not None:
                    try:
                        r = float(raw_r)
                        if r > 0:
                            configured_r = r
                    except (ValueError, TypeError):
                        pass
                max_r = configured_r if configured_r is not None else default_r
                return dist <= max_r

            if dist is None:
                # If distance cannot be computed, preserve configured delivery options
                acceptable_options = [d for d in delivery_options if d and d.get("enabled") is not False]
            else:
                pickup_covered = is_covered(pickup_opt, default_radius_map.get("PICKUP_ONLY", 25.0))
                delivery_covered = is_covered(delivery_opt, default_radius_map.get("DELIVERY", 15.0))
                instant_covered = is_covered(instant_opt, default_radius_map.get("INSTANT", 25.0))
                standard_covered = is_covered(standard_opt, default_radius_map.get("STANDARD", 300.0))
                nationwide_covered = is_covered(nationwide_opt, float('inf'))

                acceptable_options = []
                if pickup_covered and pickup_opt:
                    acceptable_options.append(pickup_opt)

                if delivery_covered and delivery_opt:
                    acceptable_options.append(delivery_opt)
                elif instant_covered and instant_opt:
                    acceptable_options.append(instant_opt)
                elif standard_covered and standard_opt:
                    acceptable_options.append(standard_opt)
                elif nationwide_covered and nationwide_opt:
                    acceptable_options.append(nationwide_opt)

            # If user explicitly filtered by a specific delivery type, apply filter
            if target_deliv_type:
                t_deliv = target_deliv_type.upper()
                if t_deliv in ("PICKUP_ONLY", "PICKUP"):
                    acceptable_options = [
                        opt for opt in acceptable_options
                        if (opt.get("type") or "").upper() in ("PICKUP_ONLY", "PICKUP", "STORE_PICKUP")
                    ]
                else:
                    acceptable_options = [
                        opt for opt in acceptable_options
                        if (opt.get("type") or "").upper() not in ("PICKUP_ONLY", "PICKUP", "STORE_PICKUP")
                    ]

            # ONLY show shop if it has at least one valid delivery option covering user location
            if dist is not None and not acceptable_options:
                continue

            shop_copy = dict(shop)
            shop_copy["delivery_options"] = acceptable_options
            shop_copy["distance_km"] = round(dist, 2) if dist is not None else 0.0

            # Ensure resolved visibility_only and is_ordering_enabled
            add_infos = shop_copy.get("additional_infos") or shop_copy.get("datas") or {}
            vis_only = shop_copy.get("visibility_only", add_infos.get("visibility_only", False))
            shop_copy["visibility_only"] = bool(vis_only)
            shop_copy["is_ordering_enabled"] = bool(shop_copy.get("is_ordering_enabled", add_infos.get("is_ordering_enabled", not vis_only)))
            if vis_only:
                shop_copy["is_ordering_enabled"] = False
                
            cats = shop_copy.get("categories") or []
            shop_copy["category"] = cats[0] if cats else ""

            filtered_shops.append(shop_copy)
                    
        # Sort by distance (closest first)
        filtered_shops.sort(key=lambda s: s.get("distance_km", 0.0))
        
        start_idx = (data.offset - 1) * data.limit
        end_idx = start_idx + data.limit
        return filtered_shops[start_idx:end_idx]

