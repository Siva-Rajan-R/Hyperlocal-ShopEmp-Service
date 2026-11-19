import os
import asyncio
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional
from icecream import ic
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text
from motor.motor_asyncio import AsyncIOMotorClient
from core.configs.settings_config import SETTINGS
from integrations.utility_service import delete_assets


class ShopPurgeService:
    """
    Automated Hard-Deletion Service for soft-deleted shops after retention period (default: 180 days).
    Permanently removes all database records, indexes, read models, and asset files across all platform services.
    """

    def __init__(self):
        self.base_pg_url = os.getenv("PLATFORM_PG_BASE_URL") or "postgresql+asyncpg://postgres:437734@127.0.0.1:5432"
        self.mongo_url = os.getenv("MONGO_DB_URL") or SETTINGS.MONGO_DB_URL or "mongodb://127.0.0.1:27017"

    def _get_pg_engine(self, db_name: str):
        return create_async_engine(f"{self.base_pg_url}/{db_name}", pool_pre_ping=True)

    async def find_expired_soft_deleted_shops(self, retention_days: int = 180) -> List[Dict[str, Any]]:
        """
        Query ShopEmployeeServiceDb for shops where is_deleted is TRUE
        and deleted_at is older than retention_days (180 days).
        """
        engine = self._get_pg_engine("ShopEmployeeServiceDb")
        threshold_date = datetime.now(timezone.utc) - timedelta(days=retention_days)

        query = text("""
            SELECT id, name, logo_url, banner_url, deleted_at, is_deleted
            FROM shops
            WHERE is_deleted = TRUE
              AND deleted_at IS NOT NULL
              AND deleted_at <= :threshold
        """)

        async with engine.connect() as conn:
            res = await conn.execute(query, {"threshold": threshold_date})
            rows = res.fetchall()
            shops = [
                {
                    "id": str(r[0]),
                    "name": r[1],
                    "logo_url": r[2],
                    "banner_url": r[3],
                    "deleted_at": r[4],
                    "is_deleted": r[5],
                }
                for r in rows
            ]

        await engine.dispose()
        return shops

    async def collect_shop_asset_urls(self, shop_id: str, shop_logo: Optional[str] = None, shop_banner: Optional[str] = None) -> List[str]:
        """
        Gathers image asset URLs for the shop and its products so they can be deleted from storage.
        """
        urls = set()
        if shop_logo:
            urls.add(shop_logo)
        if shop_banner:
            urls.add(shop_banner)

        # Query products in InventoryServiceDb
        try:
            inv_engine = self._get_pg_engine("InventoryServiceDb")
            async with inv_engine.connect() as conn:
                res = await conn.execute(
                    text("SELECT image_url FROM products WHERE shop_id = :shop_id AND image_url IS NOT NULL"),
                    {"shop_id": shop_id}
                )
                for r in res.fetchall():
                    if r[0]:
                        urls.add(r[0])
            await inv_engine.dispose()
        except Exception as e:
            ic(f"[ShopPurge] Error collecting product images for shop {shop_id}: {e}")

        # Clean URLs (filter None, empty, local placeholders)
        valid_urls = [u for u in urls if u and isinstance(u, str) and u.startswith(("http://", "https://"))]
        return valid_urls

    async def purge_postgres_records(self, shop_id: str) -> Dict[str, Any]:
        """
        Deletes all rows referencing shop_id across all PostgreSQL databases in proper relational order.
        """
        report = {}

        # 1. InventoryServiceDb
        try:
            engine = self._get_pg_engine("InventoryServiceDb")
            async with engine.begin() as conn:
                # Get product IDs
                prod_res = await conn.execute(text("SELECT id FROM products WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                prod_ids = [str(r[0]) for r in prod_res.fetchall()]

                if prod_ids:
                    # Serial numbers, batches, variants, custom fields values
                    await conn.execute(text("DELETE FROM product_serialnumbers WHERE product_id = ANY(:pids)"), {"pids": prod_ids})
                    await conn.execute(text("DELETE FROM product_batches WHERE product_id = ANY(:pids)"), {"pids": prod_ids})
                    await conn.execute(text("DELETE FROM product_variants WHERE product_id = ANY(:pids)"), {"pids": prod_ids})
                    await conn.execute(text("DELETE FROM product_custom_fields_values WHERE product_id = ANY(:pids)"), {"pids": prod_ids})

                # Direct shop_id tables
                await conn.execute(text("DELETE FROM inventory_stocks WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM inventory_pricings WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM inventory_storage_locations WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM inventory_reorder_point WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM inventory_reservations WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM product_custom_fields WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM products WHERE shop_id = :shop_id"), {"shop_id": shop_id})

            await engine.dispose()
            report["InventoryServiceDb"] = "purged"
        except Exception as e:
            report["InventoryServiceDb"] = f"error: {e}"

        # 2. StockMovAdjServiceDb
        try:
            engine = self._get_pg_engine("StockMovAdjServiceDb")
            async with engine.begin() as conn:
                adj_res = await conn.execute(text("SELECT id FROM stock_movement_adjustment WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                adj_ids = [str(r[0]) for r in adj_res.fetchall()]
                if adj_ids:
                    await conn.execute(text("DELETE FROM stock_movement_adjustment_items WHERE adjustment_id = ANY(:aids)"), {"aids": adj_ids})
                await conn.execute(text("DELETE FROM stock_movement_adjustment WHERE shop_id = :shop_id"), {"shop_id": shop_id})
            await engine.dispose()
            report["StockMovAdjServiceDb"] = "purged"
        except Exception as e:
            report["StockMovAdjServiceDb"] = f"error: {e}"

        # 3. SupplierServiceDb
        try:
            engine = self._get_pg_engine("SupplierServiceDb")
            async with engine.begin() as conn:
                sup_res = await conn.execute(text("SELECT id FROM suppliers WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                sup_ids = [str(r[0]) for r in sup_res.fetchall()]
                if sup_ids:
                    await conn.execute(text("DELETE FROM supplier_outstanding_history WHERE supplier_id = ANY(:sids)"), {"sids": sup_ids})
                    await conn.execute(text("DELETE FROM supplier_custom_fields_values WHERE supplier_id = ANY(:sids)"), {"sids": sup_ids})
                await conn.execute(text("DELETE FROM supplier_custom_fields WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM suppliers WHERE shop_id = :shop_id"), {"shop_id": shop_id})
            await engine.dispose()
            report["SupplierServiceDb"] = "purged"
        except Exception as e:
            report["SupplierServiceDb"] = f"error: {e}"

        # 4. PurchaseServiceDb
        try:
            engine = self._get_pg_engine("PurchaseServiceDb")
            async with engine.begin() as conn:
                pur_res = await conn.execute(text("SELECT id FROM purchase WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                pur_ids = [str(r[0]) for r in pur_res.fetchall()]
                if pur_ids:
                    await conn.execute(text("DELETE FROM purchase_return_items WHERE return_id IN (SELECT id FROM purchase_returns WHERE shop_id = :shop_id)"), {"shop_id": shop_id})
                    await conn.execute(text("DELETE FROM purchase_returns WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                    await conn.execute(text("DELETE FROM purchase_items_pricing WHERE purchase_item_id IN (SELECT id FROM purchase_items WHERE purchase_id = ANY(:pids))"), {"pids": pur_ids})
                    await conn.execute(text("DELETE FROM purchase_items_reorder_point WHERE purchase_item_id IN (SELECT id FROM purchase_items WHERE purchase_id = ANY(:pids))"), {"pids": pur_ids})
                    await conn.execute(text("DELETE FROM purchase_items_storagelocation WHERE purchase_item_id IN (SELECT id FROM purchase_items WHERE purchase_id = ANY(:pids))"), {"pids": pur_ids})
                    await conn.execute(text("DELETE FROM purchase_items WHERE purchase_id = ANY(:pids)"), {"pids": pur_ids})
                    await conn.execute(text("DELETE FROM purchase_history WHERE purchase_id = ANY(:pids)"), {"pids": pur_ids})
                    await conn.execute(text("DELETE FROM purchase_custom_fields_values WHERE purchase_id = ANY(:pids)"), {"pids": pur_ids})
                await conn.execute(text("DELETE FROM purchase_custom_fields WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM purchase WHERE shop_id = :shop_id"), {"shop_id": shop_id})
            await engine.dispose()
            report["PurchaseServiceDb"] = "purged"
        except Exception as e:
            report["PurchaseServiceDb"] = f"error: {e}"

        # 5. OrderServiceDb
        try:
            engine = self._get_pg_engine("OrderServiceDb")
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM exchange_items WHERE exchange_id IN (SELECT id FROM exchanges WHERE shop_id = :shop_id)"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM exchanges WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM return_items WHERE return_id IN (SELECT id FROM returns WHERE shop_id = :shop_id)"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM returns WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM online_orders WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM orders_items WHERE order_id IN (SELECT id FROM orders WHERE shop_id = :shop_id)"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM orders WHERE shop_id = :shop_id"), {"shop_id": shop_id})
            await engine.dispose()
            report["OrderServiceDb"] = "purged"
        except Exception as e:
            report["OrderServiceDb"] = f"error: {e}"

        # 6. CustomerServiceDb
        try:
            engine = self._get_pg_engine("CustomerServiceDb")
            async with engine.begin() as conn:
                cust_res = await conn.execute(text("SELECT id FROM customers WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                cust_ids = [str(r[0]) for r in cust_res.fetchall()]
                if cust_ids:
                    await conn.execute(text("DELETE FROM customer_outstanding_cleared_histories WHERE customer_id = ANY(:cids)"), {"cids": cust_ids})
                    await conn.execute(text("DELETE FROM customer_custom_fields_values WHERE customer_id = ANY(:cids)"), {"cids": cust_ids})
                await conn.execute(text("DELETE FROM customer_custom_fields WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM customers WHERE shop_id = :shop_id"), {"shop_id": shop_id})
            await engine.dispose()
            report["CustomerServiceDb"] = "purged"
        except Exception as e:
            report["CustomerServiceDb"] = f"error: {e}"

        # 7. ShopEmployeeServiceDb (Shop itself and related tables)
        try:
            engine = self._get_pg_engine("ShopEmployeeServiceDb")
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM shop_operating_hours WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM shop_delivery WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM shop_announcements WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM shop_followers WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM employees WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM subscription_transactions WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                await conn.execute(text("DELETE FROM shop_subscriptions WHERE shop_id = :shop_id"), {"shop_id": shop_id})
                # Finally permanently delete the shop
                await conn.execute(text("DELETE FROM shops WHERE id = :shop_id"), {"shop_id": shop_id})
            await engine.dispose()
            report["ShopEmployeeServiceDb"] = "purged"
        except Exception as e:
            report["ShopEmployeeServiceDb"] = f"error: {e}"

        return report

    async def purge_mongo_records(self, shop_id: str) -> Dict[str, Any]:
        """
        Deletes all documents referencing shop_id across all MongoDB databases.
        """
        report = {}
        client = AsyncIOMotorClient(self.mongo_url)

        # Mapping of db_name -> collections
        mongo_targets = {
            "ShopEmpDb": ["ShopsCollection", "EmployeesCollection", "ShopSubscriptionsCollection"],
            "ShopEmployeeServiceDb": ["shop_deletion_otps"],
            "InventoryServiceReadDb": ["ProdInvCollections"],
            "StockMovAdjServiceReadDb": ["StockMovAdjCollections"],
            "SupplierServiceReadDb": ["SupplierCollections"],
            "PurchaseServiceReadDb": ["PurchaseCollections", "PurchaseStatsCollections", "SupplierStatsCollections"],
            "OrdersDb": ["OrdersCollection", "ReturnRequests", "order_stats_collection", "customer_stats_collection", "Order_Delivery_Codes"],
            "CustomerReadDb": ["CustomerCollections"],
            "AnalyticsDb": [
                "SalesBreakdownAnalytics", "SalesOverallAnalytics", "CustomerBreakdownAnalytics",
                "ProdInvOverallAnalytics", "StockMovAdjOverallAnalytics", "PurchaseOverallAnalytics",
                "PurchaseBreakdownAnalytics", "SupplierOverallAnalytics", "ProdInvBreakdownAnalytics",
                "CustomerOverallAnalytics", "SalesDailyAnalytics", "StockMovAdjDailyAnalytics",
                "SupplierBreakdownAnalytics", "PurchaseDailyAnalytics"
            ],
            "AnalyticsServiceReadDb": ["ProductInventoryOverallAnalyticsCollections"],
            "DigitalStoreUserServiceDb": ["favourite_shops", "reviews", "user_orders", "favourite_products"],
            "NotificationServiceDb": ["notifications"],
            "UtilityServiceReadDb": ["ActivityLogsCollection"],
        }

        try:
            for db_name, collections in mongo_targets.items():
                db = client[db_name]
                deleted_counts = {}
                for coll_name in collections:
                    try:
                        coll = db[coll_name]
                        # Query matches either "shop_id": shop_id OR "id": shop_id (for ShopsCollection)
                        res = await coll.delete_many({
                            "$or": [
                                {"shop_id": shop_id},
                                {"id": shop_id}
                            ]
                        })
                        if res.deleted_count > 0:
                            deleted_counts[coll_name] = res.deleted_count
                    except Exception as ce:
                        deleted_counts[coll_name] = f"error: {ce}"
                report[db_name] = deleted_counts
        finally:
            client.close()

        return report

    async def purge_shop(self, shop_id: str, logo_url: Optional[str] = None, banner_url: Optional[str] = None) -> Dict[str, Any]:
        """
        Executes complete hard-purge for a single shop across all assets, PostgreSQL and MongoDB.
        """
        ic(f"[ShopPurge] Starting hard-purge for shop: {shop_id}")

        # 1. Collect asset URLs and delete from cloud/local storage
        asset_urls = await self.collect_shop_asset_urls(shop_id, logo_url, banner_url)
        assets_report = "none"
        if asset_urls:
            try:
                await delete_assets(asset_urls)
                assets_report = f"deleted {len(asset_urls)} assets"
            except Exception as e:
                assets_report = f"error: {e}"

        # 2. Purge PostgreSQL
        pg_report = await self.purge_postgres_records(shop_id)

        # 3. Purge MongoDB
        mongo_report = await self.purge_mongo_records(shop_id)

        ic(f"[ShopPurge] Finished hard-purge for shop: {shop_id}")
        return {
            "shop_id": shop_id,
            "assets": assets_report,
            "postgresql": pg_report,
            "mongodb": mongo_report,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

    async def run_expired_purge_job(self, retention_days: int = 180) -> Dict[str, Any]:
        """
        Main job invoked daily by background worker. Finds all shops soft-deleted >= retention_days
        and permanently hard-deletes them.
        """
        expired_shops = await self.find_expired_soft_deleted_shops(retention_days=retention_days)
        ic(f"[ShopPurge] Found {len(expired_shops)} expired shops to purge (retention: {retention_days} days).")

        results = []
        for shop in expired_shops:
            res = await self.purge_shop(
                shop_id=shop["id"],
                logo_url=shop.get("logo_url"),
                banner_url=shop.get("banner_url")
            )
            results.append(res)

        return {
            "processed_count": len(results),
            "retention_days": retention_days,
            "results": results
        }
