from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


ZTFYear = Annotated[int, Field(strict=True, ge=2000, le=2099)]


class NotificationFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ztf_years: list[ZTFYear] = Field(default_factory=list, max_length=100)
    min_abs_galactic_latitude: float | None = Field(default=None, strict=True, ge=0, le=90)


class NotificationSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    notification_count: int | None = Field(default=None, strict=True, ge=0, le=500)
    filter: NotificationFilter | None = None
