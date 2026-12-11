from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from app.api.dependencies import get_auth_service, get_current_user
from app.core.config import settings
from app.core.rate_limit import SlidingWindowRateLimiter
from app.schemas.auth import CredentialsRequest, LogoutResponse, UserResponse
from app.services.auth_service import (
    AuthService,
    DuplicateEmailError,
    InvalidCredentialsError,
    UserRecord,
    normalize_email,
)


router = APIRouter(prefix="/auth", tags=["authentication"])
auth_rate_limiter = SlidingWindowRateLimiter()


def _client_ip(request: Request) -> str:
    """Use direct peer address only; do not trust unverified forwarding headers."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _enforce_rate_limit(keys: tuple[str, ...], *, limit: int) -> None:
    allowed, retry_after = auth_rate_limiter.check_and_record(
        keys,
        limit=limit,
        window_seconds=settings.auth_rate_limit_window_seconds,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def public_user(user: UserRecord) -> UserResponse:
    return UserResponse(
        id=user.id,
        email=user.email,
        created_at=user.created_at,
        updated_at=user.updated_at,
        is_active=user.is_active,
    )


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=token,
        max_age=settings.auth_session_ttl_seconds,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
    )


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register(
    payload: CredentialsRequest,
    request: Request,
    response: Response,
    service: AuthService = Depends(get_auth_service),
) -> UserResponse:
    _enforce_rate_limit(
        (f"register:ip:{_client_ip(request)}",),
        limit=settings.auth_register_rate_limit_max_attempts,
    )
    try:
        user, token = service.register(
            payload.email,
            payload.password,
            request.cookies.get(settings.auth_cookie_name),
        )
    except DuplicateEmailError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        ) from error
    set_session_cookie(response, token)
    return public_user(user)


@router.post("/login", response_model=UserResponse)
def login(
    payload: CredentialsRequest,
    request: Request,
    response: Response,
    service: AuthService = Depends(get_auth_service),
) -> UserResponse:
    ip = _client_ip(request)
    email_key = normalize_email(payload.email)
    _enforce_rate_limit(
        (f"login:ip:{ip}", f"login:email:{email_key}"),
        limit=settings.auth_login_rate_limit_max_attempts,
    )
    try:
        user, token = service.login(
            payload.email,
            payload.password,
            request.cookies.get(settings.auth_cookie_name),
        )
    except InvalidCredentialsError as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        ) from error
    set_session_cookie(response, token)
    return public_user(user)


@router.post("/logout", response_model=LogoutResponse)
def logout(
    request: Request,
    response: Response,
    service: AuthService = Depends(get_auth_service),
) -> LogoutResponse:
    service.logout(request.cookies.get(settings.auth_cookie_name))
    response.delete_cookie(
        key=settings.auth_cookie_name,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
    )
    return LogoutResponse(status="logged_out")


@router.get("/me", response_model=UserResponse)
def current_user(user: UserRecord = Depends(get_current_user)) -> UserResponse:
    return public_user(user)
