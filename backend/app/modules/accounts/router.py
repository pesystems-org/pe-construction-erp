"""Team accounts API - mounted at ``/api/v1/accounts`` by the module loader.

GET    /me                     the caller's account and its members
PATCH  /me                     rename the account (account admin)
GET    /invites                open invites (account admin)
POST   /invites                invite an email with a role; returns the one-time link token
DELETE /invites/{invite_id}    revoke an invite (account admin)
GET    /invites/lookup         public: what an invite link is for (token in the query)
POST   /invites/accept         public: accept an invite, create the user, sign them in
PATCH  /members/{user_id}      change a member's role / (de)activate them (account admin)
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.dependencies import SessionDep, get_current_user_payload
from app.modules.accounts import team

router = APIRouter(tags=["accounts"])

Payload = Annotated[dict[str, Any], Depends(get_current_user_payload)]


class AccountRename(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(..., min_length=1, max_length=255)


class InviteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: EmailStr
    role: str = Field(default="editor", pattern=r"^(admin|manager|editor|viewer)$")


class InviteOut(BaseModel):
    id: str
    email: str
    role: str
    state: str
    expires_at: datetime | None = None
    created_at: datetime | None = None


class InviteCreated(InviteOut):
    #: Shown once. The app builds the link ``/invite/<token>`` from it.
    token: str


class InviteAccept(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    token: str = Field(..., min_length=20, max_length=200)
    full_name: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    remember: bool | None = None

    @field_validator("password")
    @classmethod
    def _strong(cls, v: str) -> str:
        from app.modules.users.schemas import _validate_strong_password

        return _validate_strong_password(v)

    @field_validator("full_name")
    @classmethod
    def _name(cls, v: str) -> str:
        from app.modules.users.schemas import _sanitize_name

        return _sanitize_name(v)


class MemberUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str | None = Field(default=None, pattern=r"^(admin|manager|editor|viewer)$")
    is_active: bool | None = None


@router.get("/me")
async def get_my_account(payload: Payload, session: SessionDep) -> dict[str, Any]:
    return await team.account_overview(session, team.caller_from_payload(payload))


@router.patch("/me")
async def rename_my_account(body: AccountRename, payload: Payload, session: SessionDep) -> dict[str, Any]:
    caller = team.caller_from_payload(payload)
    await team.rename_account(session, caller, body.name)
    await session.commit()
    return await team.account_overview(session, caller)


@router.get("/invites", response_model=list[InviteOut])
async def get_invites(payload: Payload, session: SessionDep) -> list[dict[str, Any]]:
    return [team.invite_view(i) for i in await team.list_invites(session, team.caller_from_payload(payload))]


@router.post("/invites", response_model=InviteCreated, status_code=status.HTTP_201_CREATED)
async def post_invite(body: InviteCreate, payload: Payload, session: SessionDep) -> dict[str, Any]:
    invite, token = await team.create_invite(session, team.caller_from_payload(payload), body.email, body.role)
    await session.commit()
    return {**team.invite_view(invite), "token": token}


@router.delete("/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_invite(invite_id: uuid.UUID, payload: Payload, session: SessionDep) -> None:
    await team.revoke_invite(session, team.caller_from_payload(payload), invite_id)
    await session.commit()


@router.get("/invites/lookup")
async def get_invite_lookup(session: SessionDep, token: str = Query(..., min_length=20, max_length=200)) -> dict[str, Any]:
    return await team.lookup_invite(session, token)


@router.post("/invites/accept")
async def post_invite_accept(body: InviteAccept, request: Request, response: Response, session: SessionDep) -> Any:
    from app.core.rate_limiter import client_identifier, registration_limiter
    from app.modules.users.schemas import LoginRequest
    from app.modules.users.service import UserService
    from app.modules.users.session_cookie import _browser_session

    allowed, _ = registration_limiter.is_allowed(client_identifier(request))
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many attempts, try again later")
    user = await team.accept_invite(session, body.token, body.full_name, body.password)
    await session.commit()
    from app.config import get_settings

    tokens = await UserService(session, get_settings()).login(
        LoginRequest(email=user.email, password=body.password, remember=body.remember)
    )
    await session.commit()
    return _browser_session(request, response, tokens, body.remember)


@router.patch("/members/{user_id}")
async def patch_member(user_id: uuid.UUID, body: MemberUpdate, payload: Payload, session: SessionDep) -> dict[str, Any]:
    caller = team.caller_from_payload(payload)
    await team.update_member(session, caller, user_id, role=body.role, is_active=body.is_active)
    await session.commit()
    return await team.account_overview(session, caller)
