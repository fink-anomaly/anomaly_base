from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


ZTFYear = Annotated[int, Field(strict=True, ge=2000, le=2099)]


class NotificationFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ztf_years: list[ZTFYear] = Field(default_factory=list, max_length=100)
    min_abs_galactic_latitude: float | None = Field(default=None, strict=True, ge=0, le=90)


class SparkNotificationFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')

    expression: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]


class FilterValidation(BaseModel):
    model_config = ConfigDict(extra='forbid')

    expression_hash: str = Field(pattern=r'^[0-9a-f]{64}$')
    result: Literal['valid', 'syntax', 'unsupported', 'analysis', 'execution']


class NotificationSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    notification_count: int | None = Field(default=None, strict=True, ge=0, le=500)
    filter: SparkNotificationFilter | NotificationFilter | None = None
