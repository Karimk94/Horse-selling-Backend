"""Shared lifecycle helpers for marketplace listings (Equipment, Rider Gear, Services)."""

from datetime import datetime, timedelta, timezone
import uuid

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import SOFT_DELETE_RESTORE_DAYS
from app.models import User, UserRole


async def list_admin_listings_page(
    db: AsyncSession,
    model,
    options: list,
    *,
    deleted_only: bool = False,
    status_filter: str | None = None,
    skip: int = 0,
    limit: int = 20,
):
    """Fetch paginated admin listings (active or soft-deleted) for a listing model."""
    query = select(model).options(*options)
    if deleted_only:
        query = query.where(model.deleted_at.is_not(None))
        order_col = model.deleted_at.desc()
    else:
        query = query.where(model.deleted_at.is_(None))
        if status_filter:
            query = query.where(model.status == status_filter)
        order_col = model.created_at.desc()

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0
    result = await db.execute(query.order_by(order_col).offset(skip).limit(limit))
    return total, list(result.scalars().all())


def assert_owner_or_admin(owner_id: uuid.UUID, current_user: User, action: str) -> None:
    """Raise 403 unless the current user owns the listing or is an admin."""
    if owner_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Not authorized to {action} this listing",
        )


async def fetch_listing_for_lifecycle(
    db: AsyncSession,
    model,
    listing_id: uuid.UUID,
    options: list,
    not_found_detail: str,
):
    """Fetch a listing by ID with eager-loaded relationships or raise 404."""
    query = select(model).options(*options).where(model.id == listing_id)
    item = (await db.execute(query)).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)
    return item


async def mark_listing_sold(
    db: AsyncSession,
    model,
    listing_id: uuid.UUID,
    owner_attr: str,
    options: list,
    current_user: User,
    not_found_detail: str,
):
    """Transition an approved non-deleted listing to sold for owner or admin."""
    item = await fetch_listing_for_lifecycle(db, model, listing_id, options, not_found_detail)
    assert_owner_or_admin(getattr(item, owner_attr), current_user, "mark as sold")

    if item.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Deleted listings cannot be marked as sold",
        )
    if item.status == "sold":
        return item
    if item.status != "approved":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only approved listings can be marked as sold",
        )

    item.status = "sold"
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


async def reopen_sold_listing(
    db: AsyncSession,
    model,
    listing_id: uuid.UUID,
    owner_attr: str,
    options: list,
    current_user: User,
    not_found_detail: str,
):
    """Transition a sold non-deleted listing back to approved for owner or admin."""
    item = await fetch_listing_for_lifecycle(db, model, listing_id, options, not_found_detail)
    assert_owner_or_admin(getattr(item, owner_attr), current_user, "reopen")

    if item.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Deleted listings must be restored before reopening",
        )
    if item.status == "approved":
        return item
    if item.status != "sold":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only sold listings can be reopened",
        )

    item.status = "approved"
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


async def restore_deleted_listing(
    db: AsyncSession,
    model,
    listing_id: uuid.UUID,
    owner_attr: str,
    options: list,
    current_user: User,
    not_found_detail: str,
):
    """Restore a soft-deleted listing within the restore window for owner or admin."""
    item = await fetch_listing_for_lifecycle(db, model, listing_id, options, not_found_detail)
    assert_owner_or_admin(getattr(item, owner_attr), current_user, "restore")

    if item.deleted_at is None:
        return item

    if SOFT_DELETE_RESTORE_DAYS > 0:
        restore_deadline = item.deleted_at + timedelta(days=SOFT_DELETE_RESTORE_DAYS)
        if datetime.now(timezone.utc) > restore_deadline:
            raise HTTPException(status_code=status.HTTP_410_GONE, detail="Restore window expired")

    item.deleted_at = None
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


async def soft_delete_listing(
    db: AsyncSession,
    model,
    listing_id: uuid.UUID,
    owner_attr: str,
    current_user: User,
    not_found_detail: str,
) -> None:
    """Soft-delete a listing by setting deleted_at for owner or admin."""
    stmt = select(model).where(model.id == listing_id).where(model.deleted_at.is_(None))
    item = (await db.execute(stmt)).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found_detail)

    assert_owner_or_admin(getattr(item, owner_attr), current_user, "delete")
    item.deleted_at = datetime.now(timezone.utc)
    await db.commit()

