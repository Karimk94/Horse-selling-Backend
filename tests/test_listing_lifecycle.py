"""Tests for owner and admin listing lifecycle endpoints (mark-sold, reopen, delete, restore)."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.auth import get_current_admin, get_current_user, get_optional_current_user
from app.database import get_db
from app.main import app
from app.models import (
    EquipmentListing,
    Horse,
    HorseGender,
    ListingReview,
    Offer,
    OfferStatus,
    RiderGender,
    RiderGearListing,
    ServiceListing,
    ServicePricingType,
    ServiceType,
    User,
    UserProfile,
    UserRole,
)


class FakeScalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return list(self._items)


class FakeResult:
    def __init__(self, scalar_value=None, scalars_items=None):
        self._scalar_value = scalar_value
        self._scalars_items = scalars_items or []

    def scalar(self):
        return self._scalar_value

    def scalar_one(self):
        return self._scalar_value

    def scalar_one_or_none(self):
        return self._scalar_value

    def scalars(self):
        return FakeScalars(self._scalars_items)


class FakeDB:
    def __init__(self, results=None):
        self._results = list(results or [])
        self.added = []
        self.commits = 0
        self.refreshes = 0

    async def execute(self, _stmt):
        if not self._results:
            raise AssertionError("No fake results left for execute()")
        return self._results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        self.refreshes += 1
        now = datetime.now(timezone.utc)
        if not getattr(obj, "id", None):
            obj.id = uuid.uuid4()
        if not getattr(obj, "created_at", None):
            obj.created_at = now
        obj.updated_at = now


@pytest.fixture(autouse=True)
def clear_dependency_overrides():
    app.dependency_overrides.clear()
    yield
    app.dependency_overrides.clear()


def make_user(email="seller@example.com", role=UserRole.SELLER):
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    user = User(
        id=user_id,
        email=email,
        password_hash="x",
        role=role,
        is_verified=True,
        language="en",
        created_at=now,
        updated_at=now,
    )
    user.profile = UserProfile(user_id=user_id, first_name="Test", last_name="User", phone_number="+971501234567")
    return user


def make_horse(owner: User, status: str = "approved", deleted_at=None):
    now = datetime.now(timezone.utc)
    horse = Horse(
        id=uuid.uuid4(),
        owner_id=owner.id,
        title="Desert Mirage",
        price=120000.0,
        breed="Arabian",
        age=6,
        gender=HorseGender.MARE,
        discipline="Endurance",
        height=1.55,
        description="Strong endurance mare ready for competition.",
        location_text="Dubai, UAE",
        vet_check_available=False,
        vet_certificate_url=None,
        image_url="https://example.com/horse.jpg",
        status=status,
        rejection_reason=None,
        deleted_at=deleted_at,
        created_at=now,
        updated_at=now,
    )
    horse.owner = owner
    horse.images = []
    return horse


def make_equipment(owner: User, status: str = "approved", deleted_at=None):
    now = datetime.now(timezone.utc)
    item = EquipmentListing(
        id=uuid.uuid4(),
        owner_id=owner.id,
        category_id=uuid.uuid4(),
        title="Italian Jumping Saddle",
        description="Handcrafted jumping saddle in excellent condition.",
        price=4500.0,
        quantity=1,
        brand="Prestige",
        sizes=json.dumps(["17.5 inch"]),
        custom_size=None,
        location_text="Sharjah, UAE",
        status=status,
        rejection_reason=None,
        deleted_at=deleted_at,
        created_at=now,
        updated_at=now,
    )
    item.owner = owner
    item.category = None
    item.images = []
    return item


def make_rider_gear(owner: User, status: str = "approved", deleted_at=None):
    now = datetime.now(timezone.utc)
    item = RiderGearListing(
        id=uuid.uuid4(),
        owner_id=owner.id,
        category_id=uuid.uuid4(),
        title="Certified Riding Helmet",
        description="Lightweight VG1 certified riding helmet.",
        price=1800.0,
        quantity=1,
        gender=RiderGender.UNISEX,
        sizes=json.dumps(["M"]),
        custom_size=None,
        brand="Samshield",
        location_text="Dubai, UAE",
        status=status,
        rejection_reason=None,
        deleted_at=deleted_at,
        created_at=now,
        updated_at=now,
    )
    item.owner = owner
    item.category = None
    item.images = []
    return item


def make_service(provider: User, status: str = "approved", deleted_at=None):
    now = datetime.now(timezone.utc)
    item = ServiceListing(
        id=uuid.uuid4(),
        provider_id=provider.id,
        category_id=uuid.uuid4(),
        title="Equine Transport Service",
        description="Safe climate-controlled horse transport across UAE.",
        service_type=ServiceType.COMMERCIAL_TRANSPORT,
        pricing_type=ServicePricingType.FIXED,
        price=1200.0,
        availability_calendar=None,
        location_text="Abu Dhabi, UAE",
        status=status,
        rejection_reason=None,
        deleted_at=deleted_at,
        created_at=now,
        updated_at=now,
    )
    item.provider = provider
    item.category = None
    item.images = []
    return item


LISTING_VERTICALS = [
    ("equipment", make_equipment),
    ("rider-gear", make_rider_gear),
    ("services", make_service),
]


def setup_overrides(fake_db, current_user=None, admin_user=None, optional_user=None):
    async def override_db():
        yield fake_db

    app.dependency_overrides[get_db] = override_db
    if current_user is not None:
        app.dependency_overrides[get_current_user] = lambda: current_user
    if admin_user is not None:
        app.dependency_overrides[get_current_admin] = lambda: admin_user
    if optional_user is not None:
        app.dependency_overrides[get_optional_current_user] = lambda: optional_user


@pytest.mark.asyncio
async def test_mark_horse_sold_by_owner_closes_open_offers_and_notifies():
    owner = make_user("owner@example.com", UserRole.SELLER)
    buyer = make_user("buyer@example.com", UserRole.BUYER)
    horse = make_horse(owner, status="approved")
    open_offer = Offer(
        id=uuid.uuid4(),
        horse_id=horse.id,
        buyer_id=buyer.id,
        seller_id=owner.id,
        amount=95000.0,
        status=OfferStatus.PENDING,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    open_offer.buyer = buyer

    fake_db = FakeDB([
        FakeResult(scalar_value=horse),
        FakeResult(scalars_items=[open_offer]),
    ])
    setup_overrides(fake_db, current_user=owner)

    with patch("app.main.notify_offer_participant", new=AsyncMock()) as notify_mock:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.post(f"/api/v1/horses/{horse.id}/mark-sold")

    assert res.status_code == 200
    assert res.json()["status"] == "sold"
    assert horse.status == "sold"
    assert open_offer.status == OfferStatus.CANCELLED
    assert any(isinstance(obj, ListingReview) and obj.action == "mark_sold" for obj in fake_db.added)
    notify_mock.assert_awaited_once()
    assert notify_mock.await_args.kwargs["event_type"] == "listing_sold"


@pytest.mark.asyncio
async def test_mark_horse_sold_by_admin_succeeds():
    owner = make_user("owner@example.com", UserRole.SELLER)
    admin = make_user("admin@example.com", UserRole.ADMIN)
    horse = make_horse(owner, status="approved")
    fake_db = FakeDB([
        FakeResult(scalar_value=horse),
        FakeResult(scalars_items=[]),
    ])
    setup_overrides(fake_db, current_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.post(f"/api/v1/horses/{horse.id}/mark-sold")

    assert res.status_code == 200
    assert res.json()["status"] == "sold"


@pytest.mark.asyncio
async def test_mark_horse_sold_guards():
    owner = make_user("owner@example.com", UserRole.SELLER)
    intruder = make_user("other@example.com", UserRole.BUYER)

    # 403 for non-owner/non-admin
    horse = make_horse(owner, status="approved")
    setup_overrides(FakeDB([FakeResult(scalar_value=horse)]), current_user=intruder)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_403 = await client.post(f"/api/v1/horses/{horse.id}/mark-sold")
    assert res_403.status_code == 403

    # 404 when not found
    setup_overrides(FakeDB([FakeResult(scalar_value=None)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_404 = await client.post(f"/api/v1/horses/{uuid.uuid4()}/mark-sold")
    assert res_404.status_code == 404

    # 400 when deleted
    deleted_horse = make_horse(owner, status="approved", deleted_at=datetime.now(timezone.utc))
    setup_overrides(FakeDB([FakeResult(scalar_value=deleted_horse)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_del = await client.post(f"/api/v1/horses/{deleted_horse.id}/mark-sold")
    assert res_del.status_code == 400

    # 400 when pending_review
    pending_horse = make_horse(owner, status="pending_review")
    setup_overrides(FakeDB([FakeResult(scalar_value=pending_horse)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_pend = await client.post(f"/api/v1/horses/{pending_horse.id}/mark-sold")
    assert res_pend.status_code == 400

    # Idempotent 200 when already sold
    sold_horse = make_horse(owner, status="sold")
    fake_db = FakeDB([FakeResult(scalar_value=sold_horse)])
    setup_overrides(fake_db, current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_idem = await client.post(f"/api/v1/horses/{sold_horse.id}/mark-sold")
    assert res_idem.status_code == 200
    assert res_idem.json()["status"] == "sold"
    assert fake_db.commits == 0


@pytest.mark.asyncio
async def test_reopen_deleted_horse_and_offer_on_deleted_horse_blocked():
    owner = make_user("owner@example.com", UserRole.SELLER)
    buyer = make_user("buyer@example.com", UserRole.BUYER)
    deleted_horse = make_horse(owner, status="sold", deleted_at=datetime.now(timezone.utc))

    setup_overrides(FakeDB([FakeResult(scalar_value=deleted_horse)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        reopen_res = await client.post(f"/api/v1/horses/{deleted_horse.id}/reopen")
    assert reopen_res.status_code == 400

    setup_overrides(FakeDB([FakeResult(scalar_value=None)]), current_user=buyer)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        offer_res = await client.post(
            f"/api/v1/horses/{deleted_horse.id}/offers",
            json={"amount": 100000, "message": "Interested"},
        )
    assert offer_res.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,factory", LISTING_VERTICALS)
async def test_marketplace_vertical_owner_and_admin_lifecycle(prefix, factory):
    owner = make_user("owner@example.com", UserRole.SELLER)
    admin = make_user("admin@example.com", UserRole.ADMIN)
    intruder = make_user("intruder@example.com", UserRole.BUYER)

    # Owner marks approved listing sold
    item = factory(owner, status="approved")
    setup_overrides(FakeDB([FakeResult(scalar_value=item)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.post(f"/api/v1/{prefix}/{item.id}/mark-sold")
    assert res.status_code == 200
    assert res.json()["status"] == "sold"
    assert item.status == "sold"

    # Admin reopens sold listing -> approved
    setup_overrides(FakeDB([FakeResult(scalar_value=item)]), current_user=admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_reopen = await client.post(f"/api/v1/{prefix}/{item.id}/reopen")
    assert res_reopen.status_code == 200
    assert res_reopen.json()["status"] == "approved"

    # Non-owner cannot mark sold, reopen, delete, or restore
    for action in ["mark-sold", "reopen", "restore"]:
        setup_overrides(FakeDB([FakeResult(scalar_value=item)]), current_user=intruder)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post(f"/api/v1/{prefix}/{item.id}/{action}")
        assert r.status_code == 403

    setup_overrides(FakeDB([FakeResult(scalar_value=item)]), current_user=intruder)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_del = await client.delete(f"/api/v1/{prefix}/{item.id}")
    assert r_del.status_code == 403

    # Owner soft-deletes -> 204
    setup_overrides(FakeDB([FakeResult(scalar_value=item)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        del_res = await client.delete(f"/api/v1/{prefix}/{item.id}")
    assert del_res.status_code == 204
    assert item.deleted_at is not None

    # Owner cannot mark deleted item sold -> 400
    setup_overrides(FakeDB([FakeResult(scalar_value=item)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        del_sold_res = await client.post(f"/api/v1/{prefix}/{item.id}/mark-sold")
    assert del_sold_res.status_code == 400

    # Admin restores deleted item within window -> 200
    setup_overrides(FakeDB([FakeResult(scalar_value=item)]), current_user=admin)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        restore_res = await client.post(f"/api/v1/{prefix}/{item.id}/restore")
    assert restore_res.status_code == 200
    assert item.deleted_at is None

    # Expired restore window -> 410
    expired_item = factory(owner, status="approved", deleted_at=datetime.now(timezone.utc) - timedelta(days=45))
    setup_overrides(FakeDB([FakeResult(scalar_value=expired_item)]), current_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        exp_res = await client.post(f"/api/v1/{prefix}/{expired_item.id}/restore")
    assert exp_res.status_code == 410


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,factory", LISTING_VERTICALS)
async def test_marketplace_vertical_visibility_and_admin_lists(prefix, factory):
    owner = make_user("owner@example.com", UserRole.SELLER)
    admin = make_user("admin@example.com", UserRole.ADMIN)
    buyer = make_user("buyer@example.com", UserRole.BUYER)

    # Sold item is visible publicly; deleted item hidden from non-owner buyer but visible to owner/admin
    sold_item = factory(owner, status="sold")
    deleted_item = factory(owner, status="approved", deleted_at=datetime.now(timezone.utc))

    setup_overrides(FakeDB([FakeResult(scalar_value=sold_item)]), optional_user=buyer)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_sold = await client.get(f"/api/v1/{prefix}/{sold_item.id}")
    assert res_sold.status_code == 200
    assert res_sold.json()["status"] == "sold"

    setup_overrides(FakeDB([FakeResult(scalar_value=deleted_item)]), optional_user=buyer)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_hidden = await client.get(f"/api/v1/{prefix}/{deleted_item.id}")
    assert res_hidden.status_code == 404

    setup_overrides(FakeDB([FakeResult(scalar_value=deleted_item)]), optional_user=owner)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_owner = await client.get(f"/api/v1/{prefix}/{deleted_item.id}")
    assert res_owner.status_code == 200
    assert res_owner.json()["deleted_at"] is not None

    # Admin list & deleted endpoints
    setup_overrides(
        FakeDB([
            FakeResult(scalar_value=1),
            FakeResult(scalars_items=[sold_item]),
        ]),
        admin_user=admin,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        admin_list = await client.get(f"/api/v1/admin/{prefix}?status=sold")
    assert admin_list.status_code == 200
    assert admin_list.json()["total"] == 1
    assert admin_list.json()["items"][0]["status"] == "sold"

    setup_overrides(
        FakeDB([
            FakeResult(scalar_value=1),
            FakeResult(scalars_items=[deleted_item]),
        ]),
        admin_user=admin,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        admin_deleted = await client.get(f"/api/v1/admin/{prefix}/deleted")
    assert admin_deleted.status_code == 200
    assert admin_deleted.json()["total"] == 1


@pytest.mark.asyncio
async def test_service_inquiry_blocked_when_service_sold():
    owner = make_user("owner@example.com", UserRole.SELLER)
    buyer = make_user("buyer@example.com", UserRole.BUYER)
    sold_service = make_service(owner, status="sold")

    setup_overrides(FakeDB([FakeResult(scalar_value=sold_service)]), current_user=buyer)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.post(
            f"/api/v1/services/{sold_service.id}/inquiries",
            json={
                "inquirer_name": "Ali",
                "inquirer_phone": "+971501112233",
                "message": "Need transport",
            },
        )
    assert res.status_code == 400
