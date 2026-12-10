from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.user import Token


class PersistentSessionToken(Token):
    refresh_token: str
    refresh_expires_at: datetime
    session_id: str = Field(
        pattern=r"^[a-f0-9]{32}$"
    )
    refresh_request_id: str = Field(
        pattern=r"^[a-f0-9]{64}$"
    )


class RefreshSessionRequest(BaseModel):
    refresh_token: str = Field(
        min_length=43,
        max_length=43,
        pattern=r"^[A-Za-z0-9_-]{43}$",
    )
    request_id: str = Field(
        min_length=32,
        max_length=64,
        pattern=r"^[a-f0-9]{32,64}$",
    )


class RevokeSessionRequest(BaseModel):
    refresh_token: str = Field(
        min_length=43,
        max_length=43,
        pattern=r"^[A-Za-z0-9_-]{43}$",
    )
