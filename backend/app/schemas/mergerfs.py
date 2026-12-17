from pydantic import BaseModel
from datetime import datetime

from ..config import DEFAULT_MERGERFS_OPTIONS


class MergerFSBase(BaseModel):
    name: str
    mount_point: str
    sources: list[str]
    options: str = DEFAULT_MERGERFS_OPTIONS
    auto_mount: bool = True
    enabled: bool = True


class MergerFSCreate(MergerFSBase):
    pass


class MergerFSUpdate(BaseModel):
    name: str | None = None
    mount_point: str | None = None
    sources: list[str] | None = None
    options: str | None = None
    auto_mount: bool | None = None
    enabled: bool | None = None


class MergerFSResponse(MergerFSBase):
    id: int
    created_at: datetime | None = None
    updated_at: datetime | None = None

    class Config:
        from_attributes = True


class MergerFSStatus(BaseModel):
    id: int
    name: str
    mount_point: str
    mounted: bool
    auto_mount: bool = False
    total_space: str | None = None
    used_space: str | None = None
    free_space: str | None = None
    used_percent: float | None = None
