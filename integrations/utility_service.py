import httpx
from icecream import ic
from typing import Dict, Any, Optional
from fastapi import UploadFile
import os
from dotenv import load_dotenv
load_dotenv()

# BASE_URL = "http://127.0.0.1:8000/utilities"
_raw_utility_url = (os.getenv("UTILITY_SERVICE_URL") or "http://utility-service:8000").strip().rstrip("/")
BASE_URL = _raw_utility_url if _raw_utility_url.endswith("/utilities") else f"{_raw_utility_url}/utilities"


async def get_shop_category(shop_id: str, category_id: str) -> Dict[str, Any]:
    if not shop_id or not category_id:
        return {}
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{BASE_URL}/shop-categories/by/id/{shop_id}/{category_id}")
            ic("catgory => ", response)
            if response.status_code == 200:
                data = response.json()
                if data and "data" in data:
                    return data["data"]
    except Exception as e:
        ic(f"Error fetching shop category: {e}")
    return {}


async def get_shop_unit(shop_id: str, unit_id: str) -> Dict[str, Any]:
    if not shop_id or not unit_id:
        return {}
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{BASE_URL}/shop-units/by/id/{shop_id}/{unit_id}")
            if response.status_code == 200:
                data = response.json()
                if data and "data" in data:
                    return data["data"]
    except Exception as e:
        ic(f"Error fetching shop unit: {e}")
    return {}


async def get_ui_id(shop_id: str, entity_name: str = "EMPLOYEE"):
    try:
        async with httpx.AsyncClient() as request:
            response = await request.get(f"{BASE_URL}/shop-ui-ids/next/{shop_id}/{entity_name}")
            ic("product ui id => ", response)
            if response.status_code == 200:
                data = response.json()
                if data and "data" in data:
                    return data["data"]

            return False
    except Exception as e:
        ic(f"Error fetching product ui id: {e}")
    return {}


async def sync_shop_categories(shop_id: str, categories: list[str]) -> bool:
    if not shop_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(
                f"{BASE_URL}/shop-categories/{shop_id}",
                json={"categories": categories or []}
            )
            ic(f"sync_shop_categories response => {response.status_code}")
            return response.status_code == 200
    except Exception as e:
        ic(f"Error syncing shop categories via HTTP: {e}")
    return False


async def init_shop_units(shop_id: str) -> bool:
    if not shop_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(f"{BASE_URL}/shop-units/{shop_id}", json={})
            ic(f"init_shop_units response => {response.status_code}")
            return response.status_code == 200
    except Exception as e:
        ic(f"Error initializing shop units via HTTP: {e}")
    return False


async def init_shop_ui_ids(shop_id: str) -> bool:
    if not shop_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(f"{BASE_URL}/shop-ui-ids/{shop_id}", json={})
            ic(f"init_shop_ui_ids response => {response.status_code}")
            return response.status_code == 200
    except Exception as e:
        ic(f"Error initializing shop ui ids via HTTP: {e}")
    return False


async def init_shop_defaults_http(shop_id: str, categories: list[str]) -> None:
    import asyncio
    await asyncio.gather(
        sync_shop_categories(shop_id=shop_id, categories=categories or []),
        init_shop_units(shop_id=shop_id),
        init_shop_ui_ids(shop_id=shop_id),
        return_exceptions=True,
    )


async def upload_assets(files: list[UploadFile], forward_headers: Optional[Dict[str, str]] = None):
    multipart_files = []
    for file in files:
        content = await file.read()
        multipart_files.append(
            (
                "files",
                (
                    file.filename or "upload.bin",
                    content,
                    file.content_type or "application/octet-stream",
                ),
            )
        )

    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(
                f"{BASE_URL}/upload/assets",
                files=multipart_files,
                headers=forward_headers or {},
            )
        ic(response.status_code, response.text)
        if response.status_code >= 400:
            err_desc = response.text
            try:
                err_body = response.json()
                detail = err_body.get("detail") if isinstance(err_body, dict) else None
                if isinstance(detail, dict):
                    err_desc = detail.get("description") or detail.get("msg") or str(detail)
                elif isinstance(detail, str):
                    err_desc = detail
            except Exception:
                pass
            return {"error": f"Utility service returned HTTP {response.status_code} ({BASE_URL}/upload/assets): {err_desc}"}
        return response.json()
    except Exception as e:
        ic(f"Error uploading images to {BASE_URL}/upload/assets: {e}")
        return {"error": f"Unable to reach Utility service ({BASE_URL}/upload/assets): {e}"}


async def delete_assets(urls: list[str]):
    try:
        async with httpx.AsyncClient(timeout=90) as request:
            url_tosend = f"{BASE_URL}/upload/assets"
            ic(url_tosend, urls)

            response = await request.delete(url_tosend, params=[("urls", u) for u in urls])
            ic("product ui id => ", response)
            if response.status_code == 200:
                data = response.json()
                if data and "data" in data:
                    return data["data"]

            return False
    except Exception as e:
        ic(f"Error deleting assets: {e}")
    return {}
