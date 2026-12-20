from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, constr, field_validator

from app.schemas.market import ListingItemOut


class GiftOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    item: ListingItemOut
    from_login: str
    to_login: str
    note: str | None
    seen: bool
    created_at: datetime


class GiftsPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[GiftOut]
    next_cursor: int | None


class GiftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: int = Field(ge=1, le=9_223_372_036_854_775_807)
    to_login: constr(min_length=1, max_length=64)  # type: ignore[valid-type]
    note: constr(max_length=140) | None = None  # type: ignore[misc]

    @field_validator("to_login", mode="before")
    @classmethod
    def strip_to_login(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("to_login", "note")
    @classmethod
    def reject_nul(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("Строка содержит недопустимый символ")
        return value


class UnseenCountOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int
