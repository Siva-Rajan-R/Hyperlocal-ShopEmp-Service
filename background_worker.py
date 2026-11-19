import os
from dotenv import load_dotenv
load_dotenv()
import asyncio
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy import update, or_, and_
from core.configs.settings_config import SETTINGS
from infras.primary_db.models.shop_model import ShopAnnouncements
from core.data_formats.enums.shop_enums import AnnouncementStatusEnum
from arq import cron
from arq.connections import RedisSettings
from infras.primary_db.services.shop_purge_service import ShopPurgeService

redis_url = os.getenv("PLATFORM_REDIS_URL") or "redis://127.0.0.1:6379"
redis_settings = RedisSettings.from_dsn(redis_url)


# Create database engine
engine = create_async_engine(SETTINGS.PG_DATABASE_URL)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

purge_service = ShopPurgeService()

async def purge_expired_shops_cron(ctx):
    """
    Daily maintenance cron task:
    Hard-deletes all soft-deleted shops and all their associated data
    (products, stocks, orders, customers, suppliers, analytics, images)
    that have been in is_deleted=True state for >= 180 days.
    """
    try:
        report = await purge_service.run_expired_purge_job(retention_days=180)
        print(f"[ShopPurgeCron] Completed 180-day hard purge. Result: {report}")
    except Exception as e:
        print(f"[ShopPurgeCron] Error during 180-day hard purge: {e}")

async def check_and_update_announcements(ctx):
    """
    Cron task that runs periodically to:
    1. Update scheduled announcements to 'published' if schedule_at <= current_time.
    2. Update published/scheduled announcements to 'expired' if expire_at <= current_time.
    """
    now = datetime.now(timezone.utc)
    async with SessionLocal() as session:
        async with session.begin():
            # 1. Update scheduled -> published
            stmt1 = (
                update(ShopAnnouncements)
                .where(
                    and_(
                        ShopAnnouncements.status == AnnouncementStatusEnum.SCHEDULED.value,
                        ShopAnnouncements.schedule_at <= now
                    )
                )
                .values(status=AnnouncementStatusEnum.PUBLISHED.value)
            )
            await session.execute(stmt1)

            # 2. Update published/scheduled -> expired
            stmt2 = (
                update(ShopAnnouncements)
                .where(
                    and_(
                        ShopAnnouncements.status.in_([
                            AnnouncementStatusEnum.PUBLISHED.value,
                            AnnouncementStatusEnum.SCHEDULED.value
                        ]),
                        ShopAnnouncements.expire_at.is_not(None),
                        ShopAnnouncements.expire_at <= now
                    )
                )
                .values(status=AnnouncementStatusEnum.EXPIRED.value)
            )
            await session.execute(stmt2)

async def startup(ctx):
    pass

async def shutdown(ctx):
    await engine.dispose()

class WorkerSettings:
    queue_name = "shopemp_queue"
    redis_settings = redis_settings
    on_startup = startup
    on_shutdown = shutdown
    cron_jobs = [
        cron(check_and_update_announcements, second=0),
        cron(purge_expired_shops_cron, hour=2, minute=0)
    ]

