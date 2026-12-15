"""API key management endpoints (/v1/api-keys*), strictly restricted to Keycloak JWT."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import AuthenticatedPrincipal
from backend.api.dependencies import get_db_session, require_jwt_user
from backend.shared.models import ApiKey
from backend.shared.schemas import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyListItem,
    ApiKeyListResponse,
)
from backend.shared.security import generate_api_key

router = APIRouter(prefix="/v1/api-keys", tags=["api-keys"])


@router.post(
    "",
    response_model=ApiKeyCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_api_key(
    body: ApiKeyCreateRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_jwt_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ApiKeyCreateResponse:
    """Issue a new API key for the authenticated Keycloak user."""
    plaintext_key, key_prefix, key_hash = generate_api_key()
    api_key = ApiKey(
        id=uuid.uuid4(),
        user_id=principal.user_id,
        name=body.name.strip(),
        key_prefix=key_prefix,
        key_hash=key_hash,
        is_active=True,
    )
    session.add(api_key)
    await session.commit()
    await session.refresh(api_key)

    return ApiKeyCreateResponse(
        id=api_key.id,
        name=api_key.name,
        key_prefix=api_key.key_prefix,
        api_key=plaintext_key,
        created_at=api_key.created_at,
    )


@router.get("", response_model=ApiKeyListResponse)
async def list_api_keys(
    principal: Annotated[AuthenticatedPrincipal, Depends(require_jwt_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ApiKeyListResponse:
    """List all API keys owned by the authenticated Keycloak user."""
    result = await session.execute(
        select(ApiKey)
        .where(ApiKey.user_id == principal.user_id)
        .order_by(ApiKey.created_at.desc()),
    )
    keys = result.scalars().all()
    return ApiKeyListResponse(
        items=[
            ApiKeyListItem(
                id=item.id,
                name=item.name,
                key_prefix=item.key_prefix,
                is_active=item.is_active,
                last_used_at=item.last_used_at,
                revoked_at=item.revoked_at,
                created_at=item.created_at,
            )
            for item in keys
        ],
    )


@router.delete(
    "/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_api_key(
    key_id: uuid.UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_jwt_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> Response:
    """Revoke an API key owned by the authenticated user (preserves FK integrity)."""
    result = await session.execute(
        select(ApiKey).where(
            ApiKey.id == key_id,
            ApiKey.user_id == principal.user_id,
        ),
    )
    api_key = result.scalar_one_or_none()
    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found",
        )

    if api_key.is_active or api_key.revoked_at is None:
        await session.execute(
            update(ApiKey)
            .where(ApiKey.id == api_key.id, ApiKey.user_id == principal.user_id)
            .values(
                is_active=False,
                revoked_at=func.coalesce(ApiKey.revoked_at, func.now()),
            ),
        )
        await session.commit()

    return Response(status_code=status.HTTP_204_NO_CONTENT)