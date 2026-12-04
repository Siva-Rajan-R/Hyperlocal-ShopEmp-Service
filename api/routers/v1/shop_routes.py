from fastapi import APIRouter,Depends,Query,Header,File,UploadFile,Form,Request,HTTPException
from infras.primary_db.main import get_pg_async_session,AsyncSession
from ...handlers.shop import (
    HandleShopRequest,CreateShopSchema,UpdateShopSchema,DeleteShopSchema,TimeZoneEnum,Optional,
    GetAllShopsSchema,GetShopByUserIdSchema,GetShopByIdSchema,
    CreateOperatingHoursSchema, UpdateOperatingHoursSchema,
    CreateDeliverySchema, UpdateDeliverySchema,
    CreateAnnouncementSchema, UpdateAnnouncementSchema, ShopFollowerSchema, GetBulkShopsByIdSchema, GetGeofencedShopsSchema,
    RequestShopDeletionSchema, ConfirmShopDeletionSchema
)
from core.permissions.role_checker import require_permission
from typing import Annotated,List,Literal
from icecream import ic
from pydantic import BaseModel
from integrations.utility_service import upload_assets,delete_assets

class UploadImagesSchema(BaseModel):
    user_id:str
    shop_id:str
    image_type:Literal['logo','banner']

    @classmethod
    def as_form(
        cls,
        shop_id:str=Form(...),
        image_type:Literal['logo','banner']=Form(...),
        user_id:str=Form(...)
    ):
        return cls(
            shop_id=shop_id,
            image_type=image_type,
            user_id=user_id
        )


class DeleteImagesSchema(BaseModel):
    user_id:str
    shop_id:str
    urls:List[str]
    image_type:Literal['logo','banner']

router=APIRouter(
    tags=['Shop CRUD'],
    prefix="/shops"
)

PG_ASYNC_SESSION=Annotated[AsyncSession,Depends(get_pg_async_session)]

# Write methods
@router.post('')
async def create(
    data:CreateShopSchema,
    session:PG_ASYNC_SESSION,
    auth_data: Annotated[str, Depends(require_permission("create_shop"))]
):
    ic("Auth data => ",auth_data)
    # auth_data returns user_id for shop creation
    return await HandleShopRequest(session=session).create(data=data,user_id=auth_data)

@router.put('')
async def update(
    data:UpdateShopSchema,
    session:PG_ASYNC_SESSION,
    auth_data: Annotated[dict, Depends(require_permission("update_shop"))]
):
    return await HandleShopRequest(session=session).update(data=data,user_id=auth_data["user_id"])

@router.post('/{shop_id}/delete-request')
@router.post('/{shop_id}/request-deletion')
async def request_deletion(
    shop_id: str,
    session: PG_ASYNC_SESSION,
    request: Request,
    auth_data: Annotated[dict, Depends(require_permission("delete_shop"))]
):
    import json
    user_email = None
    x_user_infos = request.headers.get("x-user-infos") or request.headers.get("X-User-Infos")
    if x_user_infos:
        try:
            user_data = json.loads(x_user_infos)
            user_email = user_data.get("email") or user_data.get("user_email")
        except Exception:
            pass
    return await HandleShopRequest(session=session).request_deletion(
        shop_id=shop_id,
        user_id=auth_data["user_id"],
        user_email=user_email
    )

@router.post('/{shop_id}/confirm-deletion')
async def confirm_deletion(
    shop_id: str,
    data: ConfirmShopDeletionSchema,
    session: PG_ASYNC_SESSION,
    auth_data: Annotated[dict, Depends(require_permission("delete_shop"))]
):
    return await HandleShopRequest(session=session).confirm_deletion(
        shop_id=shop_id,
        user_id=auth_data["user_id"],
        otp=data.otp,
        reason=data.reason
    )

@router.delete('/{shop_id}')
async def delete(
    shop_id: str,
    session: PG_ASYNC_SESSION,
    auth_data: Annotated[dict, Depends(require_permission("delete_shop"))],
    otp: Optional[str] = Query(default=None),
    reason: Optional[str] = Query(default=None)
):
    if otp:
        return await HandleShopRequest(session=session).confirm_deletion(
            shop_id=shop_id,
            user_id=auth_data["user_id"],
            otp=otp,
            reason=reason
        )
    data = DeleteShopSchema(shop_id=shop_id, otp=otp, reason=reason)
    return await HandleShopRequest(session=session).delete(data=data, user_id=auth_data["user_id"])


@router.post('/{shop_id}/complete-initial-stock-import')
@router.post('/{shop_id}/initial-stock-import/complete')
async def complete_initial_stock_import(
    shop_id: str,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).complete_initial_stock_import(shop_id=shop_id)


@router.post('/upload/images')
async def upload_images(request: Request, session:PG_ASYNC_SESSION,data:Annotated[UploadImagesSchema,Depends(UploadImagesSchema.as_form)],files:List[UploadFile]=File(...)):
    from infras.primary_db.models.shop_model import Shops
    from sqlalchemy import select

    # 1. Fetch current shop to get old image URL
    stmt = select(Shops).where(Shops.id == data.shop_id)
    shop_obj = (await session.execute(stmt)).scalar_one_or_none()

    old_url = None
    if shop_obj:
        if data.image_type == "logo" and shop_obj.logo_url:
            old_url = shop_obj.logo_url
        elif data.image_type == "banner" and shop_obj.banner_url:
            old_url = shop_obj.banner_url

    # 2. Upload new asset (forwarding gateway base URL headers so asset URLs are public)
    forward_headers = {}
    for h_name in ("x-backend-base-url", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-prefix"):
        h_val = request.headers.get(h_name)
        if h_val:
            forward_headers[h_name] = h_val
    try:
        res = await upload_assets(files=files, forward_headers=forward_headers)
    except TypeError:
        res = await upload_assets(files=files)
    ic(res, data.shop_id, data.image_type)
    
    data_list = res.get("data") if isinstance(res, dict) else res
    url = data_list[0] if isinstance(data_list, list) and len(data_list) > 0 else None
    ic(url)
    if not url:
        err_detail = res.get("error") if isinstance(res, dict) else None
        if not err_detail and isinstance(res, dict) and isinstance(res.get("detail"), dict):
            err_detail = res["detail"].get("description") or res["detail"].get("msg")
        raise HTTPException(
            status_code=500,
            detail=err_detail or "Failed to upload shop image to storage"
        )

    # 3. If previous image existed and new upload succeeded, delete old asset from storage
    if old_url and url and old_url != url:
        try:
            await delete_assets(urls=[old_url])
            ic(f"Successfully deleted previous {data.image_type} asset from storage: {old_url}")
        except Exception as e:
            ic(f"Failed to delete previous {data.image_type} asset: {e}")

    return await HandleShopRequest(session=session).update(
        user_id=data.user_id,
        data=UpdateShopSchema(
            id=data.shop_id,
            banner_url=url if data.image_type=="banner" else None,
            logo_url=url if data.image_type=="logo" else None
        )
    )


@router.delete('/upload/images')
async def delete_images(session:PG_ASYNC_SESSION,data:DeleteImagesSchema):
    deleted = await delete_assets(urls=data.urls)
    ic(deleted, data.urls, data.shop_id, data.image_type)
    return await HandleShopRequest(session=session).update(
        user_id=data.user_id,
        data=UpdateShopSchema(
            id=data.shop_id,
            banner_url="" if data.image_type=="banner" else None,
            logo_url="" if data.image_type=="logo" else None
        )
    )

# Read methods
# @router.get('/my-shops')
# async def get_my_shops(
#     session: PG_ASYNC_SESSION,
#     session_id: str = Query(None),
#     x_session_id: Optional[str] = Header(None, alias="X-Session-ID")
# ):
#     ic("Received get_my_shops request", session_id, x_session_id)
#     sess_id = session_id or x_session_id
#     if not sess_id:
#         from fastapi import HTTPException
#         raise HTTPException(status_code=401, detail="Session ID required")
    
#     import json
#     import os
#     import redis.asyncio as aioredis
#     from fastapi import HTTPException
    
#     redis_url = os.getenv("PLATFORM_REDIS_URL", "redis://localhost:6379")
#     redis_client = aioredis.Redis.from_url(redis_url, decode_responses=True)
    
#     session_data = await redis_client.get(f"SESSION:{sess_id}")
#     if not session_data:
#         raise HTTPException(status_code=401, detail="Session expired or invalid")
    
#     sess_info = json.loads(session_data)
#     user_id = sess_info.get("user_id")
    
#     data = GetShopByUserIdSchema(user_id=user_id)
#     return await HandleShopRequest(session=session).getby_userid(data=data)

@router.get('/by/user/{user_id}')
async def get_by_userid(
    user_id: str,
    session: PG_ASYNC_SESSION,
    data: GetShopByUserIdSchema = Depends()
):
    data.user_id = user_id
    return await HandleShopRequest(session=session).getby_userid(data=data)


@router.get('/by/{shop_id}')
async def get_byid(session:PG_ASYNC_SESSION,data:GetShopByIdSchema=Depends()):
    return await HandleShopRequest(session=session).getby_id(data=data)

@router.post('/by/ids')
async def get_bulk_by_ids(data: GetBulkShopsByIdSchema, session: PG_ASYNC_SESSION):
    return await HandleShopRequest(session=session).get_bulk_by_ids(data=data)

@router.post('/geofenced')
async def get_geofenced_shops(data: GetGeofencedShopsSchema, session: PG_ASYNC_SESSION):
    return await HandleShopRequest(session=session).get_geofenced_shops(data=data)

@router.get('')
async def get_all(session:PG_ASYNC_SESSION,data:GetAllShopsSchema=Depends()):
    return await HandleShopRequest(session=session).get(data=data)


# --- Operating Hours Routes ---
@router.post('/{shop_id}/operating-hours')
async def add_operating_hours(
    shop_id: str,
    data: CreateOperatingHoursSchema,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).add_operating_hours(shop_id=shop_id, data=data)

@router.get('/{shop_id}/operating-hours')
async def get_operating_hours(
    shop_id: str,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).get_operating_hours(shop_id=shop_id)

@router.put('/operating-hours/{hours_id}')
async def update_operating_hours(
    hours_id: int,
    data: UpdateOperatingHoursSchema,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).update_operating_hours(hours_id=hours_id, data=data)

@router.delete('/operating-hours/{hours_id}')
async def delete_operating_hours(
    hours_id: int,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).delete_operating_hours(hours_id=hours_id)


# --- Delivery Routes ---
@router.post('/{shop_id}/delivery')
async def add_delivery_options(
    shop_id: str,
    data: CreateDeliverySchema,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).add_delivery_options(shop_id=shop_id, data=data)

@router.get('/{shop_id}/delivery')
async def get_delivery_options(
    shop_id: str,
    session: PG_ASYNC_SESSION,
    request: Request,
    latitude: Optional[float] = Query(default=None),
    longitude: Optional[float] = Query(default=None),
):
    import json
    user_id = None
    x_user_infos = request.headers.get("x-user-infos")
    if x_user_infos:
        try:
            user_id = json.loads(x_user_infos).get("user_id")
        except Exception:
            pass
    if not user_id:
        user_id = request.headers.get("x-user-id")

    return await HandleShopRequest(session=session).get_delivery_options(
        shop_id=shop_id, latitude=latitude, longitude=longitude, user_id=user_id
    )

@router.put('/delivery/{delivery_id}')
async def update_delivery_options(
    delivery_id: int,
    data: UpdateDeliverySchema,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).update_delivery_options(delivery_id=delivery_id, data=data)

@router.delete('/delivery/{delivery_id}')
async def delete_delivery_options(
    delivery_id: int,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).delete_delivery_options(delivery_id=delivery_id)


# --- Announcements Routes ---
@router.post('/{shop_id}/announcements')
async def add_announcement(
    shop_id: str,
    data: CreateAnnouncementSchema,
    session: PG_ASYNC_SESSION,
    auth_data: Annotated[dict, Depends(require_permission("update_shop"))]
):
    return await HandleShopRequest(session=session).add_announcement(shop_id=shop_id, data=data)

@router.get('/{shop_id}/announcements')
async def get_announcements(
    shop_id: str,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).get_announcements(shop_id=shop_id)

@router.put('/{shop_id}/announcements')
async def update_announcement(
    shop_id:str,
    data: UpdateAnnouncementSchema,
    session: PG_ASYNC_SESSION,
    auth_data: Annotated[dict, Depends(require_permission("update_shop"))]
):
    return await HandleShopRequest(session=session).update_announcement(data=data,shop_id=shop_id)

@router.delete('/{shop_id}/announcements/{announcement_id}')
async def delete_announcement(
    shop_id:str,
    announcement_id: int,
    session: PG_ASYNC_SESSION,
    auth_data: Annotated[dict, Depends(require_permission("update_shop"))]
):
    return await HandleShopRequest(session=session).delete_announcement(announcement_id=announcement_id,shop_id=shop_id)


# --- Shop Followers Routes ---
@router.post('/followers')
async def follow_shop(
    data: ShopFollowerSchema,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).follow_shop(data=data)

@router.delete('/followers/{shop_id}/{user_id}')
async def unfollow_shop(
    shop_id: str,
    user_id: str,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).unfollow_shop(shop_id=shop_id, user_id=user_id)

@router.get('/followers/shop/{shop_id}')
async def get_shop_followers(
    shop_id: str,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).get_shop_followers(shop_id=shop_id)

@router.get('/followers/user/{user_id}')
async def get_user_followed_shops(
    user_id: str,
    session: PG_ASYNC_SESSION
):
    return await HandleShopRequest(session=session).get_user_followed_shops(user_id=user_id)


# --- Maintenance & Automated Retention Purge ---
@router.post('/maintenance/purge-expired')
async def trigger_purge_expired_shops(
    retention_days: int = Query(180, description="Minimum days since soft deletion to qualify for hard purge")
):
    """
    Triggers hard-purge of shops that have been soft-deleted for >= retention_days.
    Permanently deletes all products, inventory, orders, customers, suppliers, analytics, and images.
    """
    from infras.primary_db.services.shop_purge_service import ShopPurgeService
    purge_svc = ShopPurgeService()
    result = await purge_svc.run_expired_purge_job(retention_days=retention_days)
    return {
        "status": "success",
        "message": f"Purge executed for soft-deleted shops older than {retention_days} days.",
        "data": result
    }