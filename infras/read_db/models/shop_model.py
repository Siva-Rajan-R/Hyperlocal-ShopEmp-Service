from pydantic import BaseModel
from typing import Optional, List, Dict, Any

class ReadDbShopCreateModel(BaseModel):
    id: str
    ui_id: Optional[int] = None
    sequence_id: Optional[int] = None
    user_id: str
    name: str
    description: Optional[str] = None
    tagline: Optional[str] = None
    categories: List[str] = []
    business_infos: Dict[str, Any] = {}
    address: Dict[str, Any] = {}
    banner_url: Optional[str] = None
    logo_url: Optional[str] = None
    additional_infos: Optional[Dict[str, Any]] = {}  # mapped from additional_infos
    return_policy: Optional[Dict[str, Any]] = None
    visible_online: bool = False
    is_deleted: bool = False
    deleted_at: Optional[str] = None
    visibility_only: bool = False
    is_ordering_enabled: bool = True
    vacation_mode: Optional[bool] = False
    vacation_infos: Optional[Dict[str, Any]] = {}
    operating_hours: List[Dict[str, Any]] = []
    delivery_options: List[Dict[str, Any]] = []
    announcements: List[Dict[str, Any]] = []

class ReadDbShopUpdateModel(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    tagline: Optional[str] = None
    categories: Optional[List[str]] = None
    business_infos: Optional[Dict[str, Any]] = None
    address: Optional[Dict[str, Any]] = None
    banner_url: Optional[str] = None
    logo_url: Optional[str] = None
    additional_infos: Optional[Dict[str, Any]] = None
    return_policy: Optional[Dict[str, Any]] = None
    visible_online: Optional[bool] = None
    is_deleted: Optional[bool] = None
    deleted_at: Optional[str] = None
    visibility_only: Optional[bool] = None
    is_ordering_enabled: Optional[bool] = None
    vacation_mode: Optional[bool] = None
    vacation_infos: Optional[Dict[str, Any]] = None
    operating_hours: Optional[List[Dict[str, Any]]] = None
    delivery_options: Optional[List[Dict[str, Any]]] = None
    announcements: Optional[List[Dict[str, Any]]] = None

class ReadDbShopReadModel(ReadDbShopCreateModel):
    ...
