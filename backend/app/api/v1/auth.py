import hashlib
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse
from fastapi import APIRouter, Depends, HTTPException, status, Request, Response
from sqlalchemy.orm import Session
from jose import JWTError, jwt
from app.core.deps import get_current_active_superuser, get_db, get_current_user
from app.core.config import settings
from app.core.rate_limit import (
    LOGIN_RATE_LIMIT,
    MFA_RATE_LIMIT,
    REFRESH_RATE_LIMIT,
    get_email_key,
    get_mfa_subject_key,
    limiter,
)
from app.core.security import (
    verify_password, create_access_token, create_refresh_token,
    verify_access_token, verify_refresh_token, get_password_hash
)
from app.core.mfa import (
    generate_recovery_codes,
    generate_totp_qr_base64,
    generate_totp_secret,
    hash_recovery_code,
    verify_recovery_code,
    verify_totp,
)
from app.models.user import User
from app.models.user import Role, Permission, UserSession, MFAMethod, PasswordPolicy, LoginAttempt
from app.schemas.auth import (
    LoginRequest, TokenResponse,
    ChangePasswordRequest, UserCreate, UserSchema,
    RoleCreate, RoleUpdate, RoleSchema, PermissionSchema,
    UserSessionCreate, UserSessionSchema, MFAMethodCreate, MFAMethodSchema,
    PasswordPolicyCreate, PasswordPolicySchema, LoginAttemptSchema,
    MFAVerifyRequest, MFAConfirmRequest, MFACodeRequest,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])

MODULE_ROLE_MAP = {
    "hrms": {"super_admin", "hr_manager", "ceo", "manager", "employee"},
    "crm": {
        "crm_super_admin",
        "crm_org_admin",
        "crm_sales_manager",
        "crm_sales_executive",
        "crm_support_agent",
        "crm_marketing_user",
        "crm_viewer",
    },
    "project_management": {
        "pms_super_admin",
        "pms_org_admin",
        "pms_project_manager",
        "pms_team_member",
        "pms_client",
        "pms_viewer",
    },
}


def _normalize_module(module: str | None) -> str | None:
    if not module:
        return None
    value = module.strip().lower().replace("-", "_")
    if value in {"pms", "project", "project_management"}:
        return "project_management"
    if value in {"crm", "hrms"}:
        return value
    return None


def _ensure_module_login_allowed(user: User, module: str | None) -> None:
    module_key = _normalize_module(module)
    # Superusers already pass every API permission check, whichever app it is in.
    if not module_key or user.is_superuser:
        return
    role_name = user.role.name if user.role else None
    if role_name not in MODULE_ROLE_MAP[module_key]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"This account is not allowed to sign in to {module_key.replace('_', ' ').upper()}",
        )


REFRESH_COOKIE_NAME = "refresh_token"
REFRESH_COOKIE_PATH = f"{settings.API_V1_STR}/auth"
# A rotated refresh token is often replayed once by a client whose cookie jar
# lagged behind the rotation response. Tolerate that brief race, but treat any
# later reuse as theft and revoke every active session for the user.
REFRESH_REPLAY_GRACE_SECONDS = 30

# Cross-site requests cannot set a custom header without a successful CORS
# preflight. Requiring it on cookie-auth endpoints complements the Origin /
# Referer allowlist and keeps SameSite=Strict as the default cookie policy.
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_HEADER_VALUE = "hrms-app"


def _allowed_cookie_origins() -> set[str]:
    return {str(origin).strip().rstrip("/").lower() for origin in settings.BACKEND_CORS_ORIGINS}


def _request_origin(request: Request) -> str | None:
    origin = request.headers.get("origin")
    if not origin:
        referer = request.headers.get("referer")
        if referer:
            parsed = urlparse(referer)
            if parsed.scheme and parsed.netloc:
                origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin.strip().rstrip("/").lower() if origin else None


def _verify_cookie_auth_request(request: Request) -> None:
    allowed = _allowed_cookie_origins()
    if "*" in allowed:
        raise HTTPException(status_code=403, detail="Wildcard origins are not allowed for cookie auth")
    origin = _request_origin(request)
    if not origin or origin not in allowed:
        raise HTTPException(status_code=403, detail="Origin not allowed")
    if request.headers.get(CSRF_HEADER_NAME) != CSRF_HEADER_VALUE:
        raise HTTPException(status_code=403, detail="Missing or invalid CSRF header")


def _hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE_NAME,
        token,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        # Test and production both use HTTPS in real deployments; only local
        # development may send the refresh cookie without the Secure flag.
        secure=settings.ENVIRONMENT.lower() != "development",
        samesite="strict",
    )


def _within_refresh_replay_grace(rotated_at: datetime | None) -> bool:
    """Return True when a rotated token was replayed within the grace window."""
    if rotated_at is None:
        return False
    # SQLite drops tzinfo for DateTime(timezone=True); those values are stored
    # as UTC by this application, so treat them as UTC rather than local time.
    if rotated_at.tzinfo is None:
        rotated_at = rotated_at.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - rotated_at).total_seconds()
    return age < REFRESH_REPLAY_GRACE_SECONDS


def _create_session(db: Session, user: User, refresh_token: str, request: Request | None = None) -> str:
    payload = verify_refresh_token(refresh_token)
    if not payload:
        raise RuntimeError("Failed to decode freshly created refresh token")
    session_id = payload["jti"]
    session = UserSession(
        user_id=user.id,
        session_id=session_id,
        session_token_hash=_hash_refresh_token(refresh_token),
        ip_address=request.client.host if request and request.client else None,
        user_agent=request.headers.get("user-agent") if request else None,
        status="Active",
        expires_at=datetime.fromtimestamp(payload["exp"], tz=timezone.utc),
        last_seen_at=datetime.now(timezone.utc),
    )
    db.add(session)
    db.commit()
    return session_id


def _token_response(user: User, db: Session, response: Response, request: Request | None = None) -> TokenResponse:
    refresh_token = create_refresh_token(user.id)
    session_id = _create_session(db, user, refresh_token, request)
    _set_refresh_cookie(response, refresh_token)
    employee = getattr(user, "employee", None)
    return TokenResponse(
        access_token=create_access_token(user.id, session_id=session_id),
        user_id=user.id,
        email=user.email,
        role=user.role.name if user.role else None,
        is_superuser=user.is_superuser,
        employee_id=employee.id if employee else None,
    )


def _log_attempt(db: Session, user: User | None, email: str, success: bool, failure_reason: str | None = None, request: Request | None = None, mfa_attempted: bool = False, mfa_success: bool | None = None) -> None:
    db.add(LoginAttempt(
        email=email,
        user_id=user.id if user else None,
        ip_address=request.client.host if request and request.client else None,
        user_agent=request.headers.get("user-agent") if request else None,
        status="Success" if success else "Failed",
        success=success,
        failure_reason=failure_reason,
        mfa_attempted=mfa_attempted,
        mfa_success=mfa_success,
    ))


def check_lockout(db: Session, user: User) -> dict | None:
    """Returns lockout details when the account is temporarily locked."""
    policy = db.query(PasswordPolicy).filter((PasswordPolicy.is_default == True) | (PasswordPolicy.is_active == True)).order_by(PasswordPolicy.is_default.desc(), PasswordPolicy.id.desc()).first()
    attempts = policy.lockout_attempts if policy else 0
    if not policy or not attempts:
        return None
    duration = policy.lockout_duration_minutes or policy.lockout_minutes or 30
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=duration)
    recent_failures = db.query(LoginAttempt).filter(
        LoginAttempt.user_id == user.id,
        ((LoginAttempt.success == False) | (LoginAttempt.status == "Failed")),
        LoginAttempt.created_at >= cutoff,
    ).count()
    if recent_failures >= attempts:
        return {"locked": True, "attempts": recent_failures, "unlock_after_minutes": duration}
    return None


def _create_mfa_token(user: User) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=5)
    return jwt.encode(
        {"sub": str(user.id), "scope": "mfa", "type": "mfa", "exp": expire},
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )


def _decode_mfa_token(token: str) -> dict:
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.ALGORITHM],
            options={"require_exp": True},
        )
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid MFA token")
    if payload.get("scope") != "mfa" or payload.get("type") != "mfa":
        raise HTTPException(status_code=401, detail="Invalid MFA token")
    return payload


def _active_totp(db: Session, user_id: int) -> MFAMethod | None:
    return db.query(MFAMethod).filter(
        MFAMethod.user_id == user_id,
        MFAMethod.method_type.in_(["totp", "TOTP"]),
        MFAMethod.is_verified == True,
        MFAMethod.is_active == True,
    ).order_by(MFAMethod.id.desc()).first()


@router.post("/login")
@limiter.limit(LOGIN_RATE_LIMIT)
@limiter.limit(LOGIN_RATE_LIMIT, key_func=get_email_key)
def login(request_data: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == request_data.email).first()
    if user:
        lockout = check_lockout(db, user)
        if lockout:
            raise HTTPException(status_code=423, detail=f"Account locked after {lockout['attempts']} failed attempts. Try again in {lockout['unlock_after_minutes']} minutes.")
    if not user or not user.hashed_password or not verify_password(request_data.password, user.hashed_password):
        _log_attempt(db, user, request_data.email, False, "Incorrect credentials", request)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
        )
    if not user.is_active:
        _log_attempt(db, user, request_data.email, False, "Account disabled", request)
        db.commit()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is disabled")
    _ensure_module_login_allowed(user, request_data.module)

    user.last_login = datetime.now(timezone.utc)
    _log_attempt(db, user, request_data.email, True, request=request)
    db.commit()

    if user.mfa_enabled:
        return {"mfa_required": True, "mfa_token": _create_mfa_token(user), "mfa_methods": ["totp", "recovery"]}

    return _token_response(user, db, response, request)


@router.post("/mfa/verify")
@limiter.limit(MFA_RATE_LIMIT)
@limiter.limit(MFA_RATE_LIMIT, key_func=get_mfa_subject_key)
def verify_mfa_login(data: MFAVerifyRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Complete the second login phase using TOTP or a recovery code."""
    payload = _decode_mfa_token(data.mfa_token)
    user = db.query(User).filter(User.id == int(payload["sub"])).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    lockout = check_lockout(db, user)
    if lockout:
        raise HTTPException(status_code=423, detail=f"Account locked after {lockout['attempts']} failed attempts. Try again in {lockout['unlock_after_minutes']} minutes.")
    method = _active_totp(db, user.id)
    valid = False
    if data.method == "totp" and method:
        valid = verify_totp(method.secret or method.secret_ref or "", data.code)
    elif data.method == "recovery" and method:
        # Copied, because a change inside the loaded JSON is not seen as a change and never saved
        codes = [dict(item) for item in method.recovery_codes_json or []]
        for item in codes:
            if not item.get("used") and verify_recovery_code(data.code, item.get("hash", "")):
                item["used"] = True
                item["used_at"] = datetime.now(timezone.utc).isoformat()
                method.recovery_codes_json = codes
                valid = True
                break
    if not valid:
        _log_attempt(db, user, user.email, False, "Invalid MFA code", request, True, False)
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid MFA code")
    if method:
        method.last_used_at = datetime.now(timezone.utc)
    user.last_login = datetime.now(timezone.utc)
    _log_attempt(db, user, user.email, True, request=request, mfa_attempted=True, mfa_success=True)
    db.commit()
    return _token_response(user, db, response, request)


@router.post("/refresh", response_model=TokenResponse)
@limiter.limit(REFRESH_RATE_LIMIT)
def refresh_token(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    _verify_cookie_auth_request(request)

    # The refresh token is cookie-only; a request-body fallback would re-open
    # the CSRF surface this check is designed to close.
    token = request.cookies.get(REFRESH_COOKIE_NAME)
    payload = verify_refresh_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    token_hash = _hash_refresh_token(token)
    session = db.query(UserSession).filter(
        UserSession.user_id == user_id,
        UserSession.session_token_hash == token_hash,
        UserSession.status == "Active",
    ).first()
    if not session:
        # A replayed rotated token is a strong signal of token theft: revoke
        # every active session for that user, not just the stale one.
        rotated = db.query(UserSession).filter(
            UserSession.user_id == user_id,
            UserSession.session_token_hash == token_hash,
            UserSession.status == "Rotated",
        ).first()
        if rotated and not _within_refresh_replay_grace(rotated.last_seen_at):
            # Outside the grace window, reuse is a theft signal: revoke every
            # active session for that user, not just the stale one.
            db.query(UserSession).filter(
                UserSession.user_id == user_id,
                UserSession.status == "Active",
            ).update({UserSession.status: "Revoked"}, synchronize_session=False)
            db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh session is no longer active")

    user = db.query(User).filter(User.id == user_id).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")

    session.status = "Rotated"
    session.last_seen_at = datetime.now(timezone.utc)
    db.commit()

    return _token_response(user, db, response, request)


@router.get("/me", response_model=UserSchema)
def get_me(current_user: User = Depends(get_current_user)):
    employee = getattr(current_user, "employee", None)
    return {
        "id": current_user.id,
        "email": current_user.email,
        "is_active": current_user.is_active,
        "is_superuser": current_user.is_superuser,
        "role": current_user.role,
        "employee_id": employee.id if employee else None,
    }


@router.post("/change-password")
def change_password(
    data: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(data.current_password, current_user.hashed_password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect")
    if len(data.new_password) < 8:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password must be at least 8 characters")

    current_user.hashed_password = get_password_hash(data.new_password)
    db.commit()
    return {"message": "Password changed successfully"}


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _verify_cookie_auth_request(request)

    auth = request.headers.get("Authorization", "")
    payload = verify_access_token(auth[7:]) if auth.startswith("Bearer ") else None
    session_id = payload.get("sid") if payload else None
    if session_id:
        db.query(UserSession).filter(
            UserSession.user_id == current_user.id,
            UserSession.status == "Active",
            UserSession.session_id == session_id,
        ).update({UserSession.status: "Revoked"}, synchronize_session=False)
        db.commit()

    refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if refresh_token:
        db.query(UserSession).filter(
            UserSession.user_id == current_user.id,
            UserSession.session_token_hash == _hash_refresh_token(refresh_token),
            UserSession.status == "Active",
        ).update({UserSession.status: "Revoked"}, synchronize_session=False)
        db.commit()

    response.delete_cookie(REFRESH_COOKIE_NAME, path=REFRESH_COOKIE_PATH)
    return {"message": "Logged out successfully"}


@router.post("/mfa/setup")
def setup_mfa(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Start TOTP MFA setup and return one-time recovery codes."""
    secret = generate_totp_secret()
    qr_base64 = generate_totp_qr_base64(secret, current_user.email)
    codes = generate_recovery_codes(10)
    method = MFAMethod(
        user_id=current_user.id,
        method_type="totp",
        secret=secret,
        secret_ref=secret,
        is_primary=True,
        is_verified=False,
        is_active=True,
        recovery_codes_json=[{"hash": hash_recovery_code(code), "used": False} for code in codes],
    )
    try:
        db.add(method)
        db.commit()
        db.refresh(method)
    except Exception:
        db.rollback()
        raise
    return {"secret": secret, "qr_base64": qr_base64, "recovery_codes": codes, "method_id": method.id}


@router.post("/mfa/confirm")
def confirm_mfa(
    data: MFAConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Verify the setup code and enable TOTP MFA for the current user."""
    method = db.query(MFAMethod).filter(MFAMethod.id == data.method_id, MFAMethod.user_id == current_user.id).first()
    if not method:
        raise HTTPException(status_code=404, detail="MFA method not found")
    if not verify_totp(method.secret or method.secret_ref or "", data.code):
        raise HTTPException(status_code=401, detail="Incorrect code. Please try again.")
    try:
        db.query(MFAMethod).filter(
            MFAMethod.user_id == current_user.id,
            MFAMethod.method_type.in_(["totp", "TOTP"]),
            MFAMethod.id != method.id,
        ).update({MFAMethod.is_active: False})
        method.is_verified = True
        method.verified_at = datetime.now(timezone.utc)
        method.enabled_at = method.verified_at
        method.is_active = True
        current_user.mfa_enabled = True
        current_user.mfa_enforced_at = datetime.now(timezone.utc)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"success": True, "recovery_code_count": len(method.recovery_codes_json or [])}


@router.delete("/mfa/disable")
def disable_mfa(
    data: MFACodeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Disable TOTP MFA after verifying the current code."""
    method = _active_totp(db, current_user.id)
    if not method or not verify_totp(method.secret or method.secret_ref or "", data.code):
        raise HTTPException(status_code=401, detail="Invalid MFA code")
    try:
        method.is_active = False
        current_user.mfa_enabled = False
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"success": True}


@router.get("/mfa/status")
def mfa_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return current MFA state for the logged-in user."""
    method = _active_totp(db, current_user.id)
    codes = method.recovery_codes_json if method else []
    remaining = len([code for code in (codes or []) if not code.get("used")])
    return {
        "mfa_enabled": bool(current_user.mfa_enabled and method),
        "method_type": method.method_type if method else None,
        "verified_at": method.verified_at or method.enabled_at if method else None,
        "recovery_codes_remaining": remaining,
    }


@router.post("/mfa/regenerate-recovery-codes")
def regenerate_recovery_codes(
    data: MFACodeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Regenerate one-time recovery codes after TOTP verification."""
    method = _active_totp(db, current_user.id)
    if not method or not verify_totp(method.secret or method.secret_ref or "", data.code):
        raise HTTPException(status_code=401, detail="Invalid MFA code")
    codes = generate_recovery_codes(10)
    try:
        method.recovery_codes_json = [{"hash": hash_recovery_code(code), "used": False} for code in codes]
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"recovery_codes": codes}


@router.get("/users", response_model=list[UserSchema])
def list_users(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    return db.query(User).order_by(User.email).all()


@router.post("/users", response_model=UserSchema, status_code=status.HTTP_201_CREATED)
def create_user(
    data: UserCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    existing = db.query(User).filter(User.email == data.email).first()
    if existing:
        raise HTTPException(status_code=400, detail="User email already exists")
    if data.role_id:
        role = db.query(Role).filter(Role.id == data.role_id).first()
        if not role:
            raise HTTPException(status_code=404, detail="Role not found")
    user = User(
        email=data.email,
        hashed_password=get_password_hash(data.password),
        role_id=data.role_id,
        is_superuser=data.is_superuser,
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@router.get("/permissions", response_model=list[PermissionSchema])
def list_permissions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        from app.core.deps import RequirePermission
        RequirePermission("company_manage")(current_user)
    return db.query(Permission).order_by(Permission.module, Permission.name).all()


@router.get("/roles", response_model=list[RoleSchema])
def list_roles(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        from app.core.deps import RequirePermission
        RequirePermission("company_manage")(current_user)
    return db.query(Role).order_by(Role.name).all()


@router.post("/roles", response_model=RoleSchema, status_code=status.HTTP_201_CREATED)
def create_role(
    data: RoleCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Superuser privileges required")
    role = Role(name=data.name, description=data.description, is_system=False)
    if data.permission_ids:
        role.permissions = db.query(Permission).filter(Permission.id.in_(data.permission_ids)).all()
    db.add(role)
    db.commit()
    db.refresh(role)
    return role


@router.put("/roles/{role_id}", response_model=RoleSchema)
def update_role(
    role_id: int,
    data: RoleUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Superuser privileges required")
    role = db.query(Role).filter(Role.id == role_id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    if data.name is not None:
        role.name = data.name
    if data.description is not None:
        role.description = data.description
    if data.permission_ids is not None:
        role.permissions = db.query(Permission).filter(Permission.id.in_(data.permission_ids)).all()
    db.commit()
    db.refresh(role)
    return role


@router.delete("/roles/{role_id}")
def delete_role(
    role_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.is_superuser:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Superuser privileges required")
    role = db.query(Role).filter(Role.id == role_id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    if role.is_system:
        raise HTTPException(status_code=400, detail="System roles cannot be deleted")
    db.delete(role)
    db.commit()
    return {"message": "Role deleted"}


@router.post("/sessions", response_model=UserSessionSchema, status_code=201)
def create_user_session(
    data: UserSessionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    item = UserSession(**data.model_dump(), last_seen_at=datetime.now(timezone.utc))
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.get("/sessions", response_model=list[UserSessionSchema])
def list_user_sessions(
    user_id: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    query = db.query(UserSession)
    if user_id:
        query = query.filter(UserSession.user_id == user_id)
    return query.order_by(UserSession.id.desc()).limit(300).all()


@router.put("/sessions/{session_id}/revoke", response_model=UserSessionSchema)
def revoke_user_session(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    item = db.query(UserSession).filter(UserSession.id == session_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Session not found")
    item.status = "Revoked"
    db.commit()
    db.refresh(item)
    return item


@router.post("/mfa-methods", response_model=MFAMethodSchema, status_code=201)
def create_mfa_method(
    data: MFAMethodCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    item = MFAMethod(**data.model_dump())
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.put("/mfa-methods/{method_id}/verify", response_model=MFAMethodSchema)
def verify_mfa_method(
    method_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    item = db.query(MFAMethod).filter(MFAMethod.id == method_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="MFA method not found")
    item.is_verified = True
    item.enabled_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(item)
    return item


@router.post("/password-policies", response_model=PasswordPolicySchema, status_code=201)
def create_password_policy(
    data: PasswordPolicyCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    if data.is_active:
        db.query(PasswordPolicy).update({PasswordPolicy.is_active: False})
    if data.is_default:
        db.query(PasswordPolicy).update({PasswordPolicy.is_default: False})
    item = PasswordPolicy(**data.model_dump())
    item.require_symbol = data.require_special or data.require_symbol
    item.expiry_days = data.max_age_days or data.expiry_days
    item.lockout_minutes = data.lockout_duration_minutes or data.lockout_minutes
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.get("/password-policies", response_model=list[PasswordPolicySchema])
def list_password_policies(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    return db.query(PasswordPolicy).order_by(PasswordPolicy.id.desc()).all()


@router.put("/password-policies/{policy_id}", response_model=PasswordPolicySchema)
def update_password_policy(
    policy_id: int,
    data: PasswordPolicyCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    """Update password, lockout, and MFA policy settings."""
    item = db.query(PasswordPolicy).filter(PasswordPolicy.id == policy_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Password policy not found")
    try:
        if data.is_default:
            db.query(PasswordPolicy).filter(PasswordPolicy.id != policy_id).update({PasswordPolicy.is_default: False})
        for key, value in data.model_dump().items():
            if hasattr(item, key):
                setattr(item, key, value)
        item.require_symbol = data.require_special or data.require_symbol
        item.expiry_days = data.max_age_days or data.expiry_days
        item.lockout_minutes = data.lockout_duration_minutes or data.lockout_minutes
        db.commit()
        db.refresh(item)
    except Exception:
        db.rollback()
        raise
    return item


@router.post("/password-policies/{policy_id}/enforce-mfa")
def enforce_policy_mfa(
    policy_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_superuser),
):
    """Enable MFA enforcement on a password policy and report remaining users."""
    item = db.query(PasswordPolicy).filter(PasswordPolicy.id == policy_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Password policy not found")
    try:
        item.mfa_required = True
        users_without_mfa = db.query(User).filter(User.is_active == True, (User.mfa_enabled == False) | (User.mfa_enabled.is_(None))).count()
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"updated": True, "users_without_mfa": users_without_mfa}


@router.get("/login-attempts", response_model=list[LoginAttemptSchema])
def list_login_attempts(
    email: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(LoginAttempt)
    if not current_user.is_superuser:
        query = query.filter(LoginAttempt.user_id == current_user.id)
    if email:
        query = query.filter(LoginAttempt.email == email)
    return query.order_by(LoginAttempt.id.desc()).limit(300).all()
