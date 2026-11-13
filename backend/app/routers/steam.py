import re

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user
from app.models import SteamAccount, User
from app.schemas import SteamAccountOut, SteamBindRequest, SteamBindingOut
from app.security import utc_now

router = APIRouter(prefix="/steam", tags=["steam"])

# SteamID64 是 17 位数字，个人账号以 7656 开头；其余格式在入库前统一换算。
_STEAM_ID64_BASE = 76561197960265728
_STEAM_ID64_RE = re.compile(r"7656\d{13}")
_PROFILE_URL_RE = re.compile(r"steamcommunity\.com/profiles/(\d{17})", re.IGNORECASE)
_STEAM_ID2_RE = re.compile(r"STEAM_[0-5]:([01]):(\d+)", re.IGNORECASE)
_STEAM_ID3_RE = re.compile(r"\[?U:1:(\d+)\]?", re.IGNORECASE)


def normalize_steam_id(raw: str) -> str:
    """把 SteamID64、个人资料链接、SteamID2/3 统一转换为 SteamID64。"""
    value = raw.strip()

    if (match := _PROFILE_URL_RE.search(value)) is not None:
        value = match.group(1)
    elif (match := _STEAM_ID2_RE.fullmatch(value)) is not None:
        value = str(_STEAM_ID64_BASE + int(match.group(2)) * 2 + int(match.group(1)))
    elif (match := _STEAM_ID3_RE.fullmatch(value)) is not None:
        value = str(_STEAM_ID64_BASE + int(match.group(1)))

    if _STEAM_ID64_RE.fullmatch(value) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid SteamID64",
        )
    return value


def _get_binding(db: Session, user_id: int) -> SteamAccount | None:
    # user_id 是主键，直接按主键取即可。
    return db.get(SteamAccount, user_id)


@router.get("/binding", response_model=SteamBindingOut)
def get_binding(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamBindingOut:
    binding = _get_binding(db, current_user.id)
    return SteamBindingOut(
        bound=binding is not None,
        steam_account=SteamAccountOut.model_validate(binding) if binding is not None else None,
    )


@router.post("/binding", response_model=SteamAccountOut, status_code=status.HTTP_201_CREATED)
def bind_steam_account(
    payload: SteamBindRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamAccount:
    steam_id = normalize_steam_id(payload.steam_id)

    if _get_binding(db, current_user.id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account already has a bound Steam account",
        )

    owner = db.scalar(select(SteamAccount).where(SteamAccount.steam_id == steam_id))
    if owner is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Steam account is already bound to another account",
        )

    binding = SteamAccount(user_id=current_user.id, steam_id=steam_id, bound_at=utc_now())
    db.add(binding)
    try:
        db.commit()
    except IntegrityError:
        # user_id / steam_id 上的 UNIQUE 约束兜住并发绑定。
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Steam account binding conflict",
        ) from None

    db.refresh(binding)
    return binding


@router.delete("/binding", status_code=status.HTTP_204_NO_CONTENT)
def unbind_steam_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    binding = _get_binding(db, current_user.id)
    if binding is not None:
        db.delete(binding)
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
