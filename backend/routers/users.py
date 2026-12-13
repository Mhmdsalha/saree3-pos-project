"""router: /users/*"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import get_password_hash
from database import get_db
from models import User
from routers.deps import get_current_user, require_admin_only
from schemas import UserCreate, UserOut, UserUpdate
from services import audit_service

router = APIRouter(prefix="/users", tags=["users"])

_AUDIT_FIELDS = ("name", "username", "phone", "role", "cashier_number", "is_active")


async def _ensure_not_last_admin(db: AsyncSession, user: User) -> None:
    others = (
        await db.execute(
            select(func.count(User.id)).where(User.role == "admin", User.is_active == True, User.id != user.id)
        )
    ).scalar_one()
    if not others:
        raise HTTPException(status_code=409, detail="لا يمكن إيقاف آخر مدير في النظام أو تغيير دوره")


async def _get_user(db: AsyncSession, user_id: int) -> User:
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="المستخدم غير موجود")
    return user


@router.get("/me", response_model=UserOut)
async def get_me(user=Depends(get_current_user)):
    return user


@router.get("", response_model=list[UserOut])
async def get_users(db: AsyncSession = Depends(get_db), _=Depends(require_admin_only)):
    result = await db.execute(select(User))
    return result.scalars().all()


@router.post("", response_model=UserOut)
async def create_user(
    data: UserCreate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin_only),
):
    result = await db.execute(select(User).where(User.username == data.username))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="اسم المستخدم موجود مسبقاً")
    new_user = User(
        name=data.name, username=data.username, phone=data.phone,
        hashed_password=get_password_hash(data.password),
        role=data.role, cashier_number=data.cashier_number,
    )
    db.add(new_user)
    await db.flush()
    audit_service.record(
        db, user_id=admin.id, action="user.create", entity_type="user", entity_id=new_user.id,
        after=audit_service.snapshot(new_user, _AUDIT_FIELDS),
    )
    await db.commit()
    await db.refresh(new_user)
    return new_user


@router.put("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    data: UserUpdate,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin_only),
):
    u = await _get_user(db, user_id)
    changes = data.model_dump(exclude_unset=True)
    # الحقول الإلزامية: null يعني "بدون تغيير" وليس مسح القيمة
    for field in ("name", "role", "is_active", "password"):
        if field in changes and changes[field] is None:
            changes.pop(field)

    loses_admin = u.role == "admin" and u.is_active and (
        changes.get("role", "admin") != "admin" or changes.get("is_active", True) is False
    )
    if loses_admin:
        await _ensure_not_last_admin(db, u)

    before = audit_service.snapshot(u, _AUDIT_FIELDS)
    password = changes.pop("password", None)
    for key, value in changes.items():
        setattr(u, key, value)
    if password:
        u.hashed_password = get_password_hash(password)
    if password or u.role != before["role"] or bool(u.is_active) != bool(before["is_active"]):
        u.token_version = int(u.token_version or 0) + 1

    old, new = audit_service.changed(before, audit_service.snapshot(u, _AUDIT_FIELDS))
    if password:
        new["password_changed"] = True
    if new:
        audit_service.record(
            db, user_id=admin.id, action="user.update", entity_type="user", entity_id=u.id, before=old, after=new,
        )
    await db.commit()
    await db.refresh(u)
    return u


@router.delete("/{user_id}")
async def delete_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin_only),
):
    u = await _get_user(db, user_id)
    if u.id == admin.id:
        raise HTTPException(status_code=409, detail="لا يمكنك إيقاف حسابك الحالي")
    if u.role == "admin" and u.is_active:
        await _ensure_not_last_admin(db, u)
    if u.is_active:
        u.is_active = False
        u.token_version = int(u.token_version or 0) + 1
        audit_service.record(
            db, user_id=admin.id, action="user.deactivate", entity_type="user", entity_id=u.id,
            before={"is_active": True}, after={"is_active": False},
        )
    await db.commit()
    return {"ok": True}
