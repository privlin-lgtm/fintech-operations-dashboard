from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID, uuid4

import anyio.to_thread

from app.core.exceptions import AuthenticationError, ConflictError
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decrypt_mfa_secret,
    hash_token,
    verify_mfa_code,
    verify_password,
    verify_token,
)
from app.db.session import commit_before_error
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.repositories.audit_log import AuditLogRepository
from app.repositories.refresh_token import RefreshTokenRepository
from app.repositories.user import UserRepository
from app.schemas.auth import LoginRequest, TokenResponse

# Sentinel resource_id for audit entries where there's no real resource to
# point at yet (e.g. a failed login against an email that matches no user).
_UNKNOWN_RESOURCE = UUID(int=0)

# Shown for an unknown email, a wrong password and a locked account alike.
_LOGIN_REJECTED = (
    "Invalid email or password. After several failed attempts, "
    "sign-in is paused for a few minutes."
)

# Two tabs may send the same refresh token at about the same time. A second use
# this soon after the first is refused, but doesn't end the session.
_OVERLAPPING_REFRESH = timedelta(seconds=10)


class AuthService:
    def __init__(
        self,
        user_repo: UserRepository,
        refresh_token_repo: RefreshTokenRepository,
        audit_repo: AuditLogRepository,
    ) -> None:
        self.user_repo = user_repo
        self.refresh_token_repo = refresh_token_repo
        self.audit_repo = audit_repo

    def _record_rejected_login(self, user: User | None, email: str, reason: str) -> None:
        self.audit_repo.record_security_event(
            actor_id=user.id if user else None,
            action="login_failed",
            resource_type="user",
            resource_id=user.id if user else _UNKNOWN_RESOURCE,
            metadata={"email": email, "reason": reason},
        )

    async def _check_password(self, password: str, user: User | None) -> bool:
        """In a worker thread: hashing is slow on purpose, and on the event
        loop it would stall every other request."""
        rounds = await self.user_repo.highest_password_rounds()
        return await anyio.to_thread.run_sync(
            partial(
                verify_password, password, user.hashed_password if user else None, rounds=rounds
            )
        )

    async def authenticate(self, credentials: LoginRequest) -> User:
        """Until the password has been verified, every rejection reads the
        same and costs one password check, so that a caller can't find out
        which emails are registered. Audit entries carry the real reason, and
        are queued before a failure is counted so they are kept even if saving
        the count fails. login() turns a ConflictError into the same rejection."""
        email = credentials.email
        user = await self.user_repo.get_for_login(email)

        if user is not None and user.locked_until and user.locked_until > datetime.now(UTC):
            self._record_rejected_login(user, email, "account_locked")
            await self._check_password(credentials.password, user)
            raise AuthenticationError(_LOGIN_REJECTED)

        if not await self._check_password(credentials.password, user):
            self._record_rejected_login(user, email, "bad_credentials")
            if user is not None:
                await self.user_repo.record_failed_login(user)
            raise AuthenticationError(_LOGIN_REJECTED)
        assert user is not None  # the check fails without an account

        if not user.is_active:
            self._record_rejected_login(user, email, "account_deactivated")
            raise AuthenticationError("User account is deactivated")

        if user.mfa_enabled:
            if not credentials.mfa_code:
                # Not counted as a failure: it is the first step of every
                # MFA sign-in from the login page.
                self._record_rejected_login(user, email, "mfa_code_missing")
                raise AuthenticationError("MFA code required")
            step = None
            if user.mfa_secret:
                step = verify_mfa_code(
                    decrypt_mfa_secret(user.mfa_secret),
                    credentials.mfa_code,
                    last_used_step=user.mfa_last_used_step,
                )
            if step is None:
                self._record_rejected_login(user, email, "bad_mfa_code")
                await self.user_repo.record_failed_login(user)
                raise AuthenticationError("Invalid MFA code")
            user.mfa_last_used_step = step

        await self.user_repo.reset_failed_login(user)
        return user

    async def login(
        self, credentials: LoginRequest, replaced_refresh_token: str | None = None
    ) -> tuple[TokenResponse, str, datetime]:
        """The new cookie overwrites the browser's current one, so the session
        that one belonged to ends: nobody could sign out of it any more."""
        replaced = await self._stored_token(replaced_refresh_token)
        try:
            if replaced is not None:
                # Before the user's row is locked, the order logout uses, so
                # that the two can't deadlock.
                await self.refresh_token_repo.lock_session(replaced)
            user = await self.authenticate(credentials)
            if replaced is not None and await self._end_session(replaced):
                await self.audit_repo.record(
                    actor_id=user.id,
                    action="session_replaced",
                    resource_type="user",
                    resource_id=replaced.user_id,
                )
        except ConflictError as exc:
            self._record_rejected_login(None, credentials.email, "account_busy")
            raise AuthenticationError(_LOGIN_REJECTED) from exc
        await self.user_repo.update_last_login(user)
        response, refresh_token, expires_at = await self._issue_tokens(user, session_id=uuid4())
        await self.audit_repo.record(
            actor_id=user.id, action="login", resource_type="user", resource_id=user.id
        )
        return response, refresh_token, expires_at

    async def refresh(self, refresh_token: str | None) -> tuple[TokenResponse, str, datetime]:
        if not refresh_token:
            raise AuthenticationError("No refresh token supplied")

        try:
            payload = verify_token(refresh_token, expected_type="refresh")
        except ValueError as exc:
            raise AuthenticationError(str(exc)) from exc

        stored = await self._stored_token(refresh_token)
        if stored is None or stored.is_expired:
            raise AuthenticationError("Refresh token has been revoked or has expired")

        await self.refresh_token_repo.lock_session(stored)
        # Rotate: this refresh token is single-use, so a stolen and replayed one
        # can never mint a new pair. The revoke itself decides: a parallel
        # request may have used the token since it was read above.
        if not await self.refresh_token_repo.revoke(stored):
            await self._handle_revoked_token_use(stored)
            raise AuthenticationError("Refresh token has been revoked or has expired")

        user = await self.user_repo.get_active_by_id(UUID(payload["sub"]))
        if user is None:
            raise AuthenticationError("User not found or inactive")

        return await self._issue_tokens(user, session_id=stored.session_id)

    async def _handle_revoked_token_use(self, token: RefreshToken) -> None:
        """A token that was already exchanged for a new one may be a stolen copy,
        or the new one may be in a thief's hands, so its session ends. Expects
        the session's lock."""
        await self.refresh_token_repo.session.refresh(token)
        replaced = await self.refresh_token_repo.was_replaced(token)
        assert token.revoked_at is not None  # why refresh() refused it
        overlapped = datetime.now(UTC) - token.revoked_at < _OVERLAPPING_REFRESH
        # Recorded once per token and address, so a loop can't flood the audit log.
        user_id, token_id = token.user_id, token.id  # unloaded if ending the session fails
        recorded = await self.audit_repo.has_refresh_rejected(token_id)
        ended = False
        try:
            if replaced and not overlapped and await self._end_session(token):
                await commit_before_error(self.refresh_token_repo.session)
                ended = True
        except ConflictError:
            pass  # the user's row is busy; the next use tries again
        finally:
            if ended or not recorded:
                self.audit_repo.record_security_event(
                    actor_id=user_id,
                    action="refresh_rejected",
                    resource_type="refresh_token",
                    resource_id=token_id,
                    metadata={
                        # "signed_out" is usually a request that was already under way.
                        "reason": "reused" if replaced else "signed_out",
                        "session_ended": ended,
                    },
                )

    async def _end_session(self, token: RefreshToken) -> bool:
        """Ends the session the token came from; False if it was already over.
        Access tokens aren't tied to a session, so all of the user's stop
        working; their other sessions get new ones by refreshing. Expects the
        session's lock."""
        if not await self.refresh_token_repo.revoke_session(token):
            return False
        user = await self.user_repo.get_by_id(token.user_id)
        if user is not None:
            await self.user_repo.bump_token_version(user)
        return True

    async def logout(self, refresh_token: str | None, actor: User) -> bool:
        """False if the browser's cookie must be kept, because it is, or by now
        may be, that of someone who signed in from another tab: the refresh token
        is another user's, or its session was already over."""
        stored = await self._stored_token(refresh_token)
        delete_cookie = stored is None
        if stored is not None and stored.user_id == actor.id:
            await self.refresh_token_repo.lock_session(stored)
            delete_cookie = await self.refresh_token_repo.revoke_session(stored)

        # Bumping token_version invalidates every access token already issued
        # to this user, not just the one on this request — logout means
        # logged out, not "logged out on this device in ~30 minutes."
        await self.user_repo.bump_token_version(actor)
        await self.audit_repo.record(
            actor_id=actor.id, action="logout", resource_type="user", resource_id=actor.id
        )
        return delete_cookie

    async def _stored_token(self, refresh_token: str | None) -> RefreshToken | None:
        if not refresh_token:
            return None
        return await self.refresh_token_repo.get_by_hash(hash_token(refresh_token))

    async def _issue_tokens(
        self, user: User, *, session_id: UUID
    ) -> tuple[TokenResponse, str, datetime]:
        claims = {"role": user.role.name, "tv": user.token_version}
        access_token = create_access_token(user.id, extra_claims=claims)
        refresh_token, _jti, expires_at = create_refresh_token(user.id)
        await self.refresh_token_repo.add(
            RefreshToken(
                user_id=user.id,
                session_id=session_id,
                token_hash=hash_token(refresh_token),
                expires_at=expires_at,
            )
        )
        # The refresh token never appears in the JSON body — the endpoint
        # sets it as an httpOnly cookie instead, so it's out of JS's reach.
        return TokenResponse(access_token=access_token), refresh_token, expires_at
