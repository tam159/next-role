from typing import NotRequired
from uuid import UUID

from starlette.authentication import (
    AuthCredentials,
    AuthenticationBackend,
    AuthenticationError,
    BaseUser,
)
from starlette.exceptions import HTTPException
from starlette.requests import HTTPConnection
from typing_extensions import TypedDict

from server.api.auth.langsmith.client import auth_client
from server.api.auth.studio_user import StudioUser
from server.api.config import (
    LANGSMITH_AUTH_VERIFY_TENANT_ID,
    LANGSMITH_DEPLOYMENT_AUTH_ENABLED,
    LANGSMITH_DEPLOYMENT_AUTH_ENDPOINT,
    LANGSMITH_HOST_PROJECT_ID,
    LANGSMITH_TENANT_ID,
)


class AuthDict(TypedDict):
    organization_id: str
    tenant_id: str
    user_id: NotRequired[str]
    ls_user_id: NotRequired[str]
    user_email: NotRequired[str]
    authorized_deployment_id: NotRequired[str]


class AuthCacheEntry(TypedDict):
    credentials: AuthCredentials
    user: StudioUser


class LangsmithAuthBackend(AuthenticationBackend):
    def __init__(self, *, base_url: str | None = None):
        from server.api.utils.cache import LRUCache  # noqa: PLC0415

        self._cache = LRUCache[AuthCacheEntry](max_size=1000, ttl=60)
        self._base_url = base_url
        self._deployment_id = None
        if LANGSMITH_DEPLOYMENT_AUTH_ENABLED:
            if not LANGSMITH_AUTH_VERIFY_TENANT_ID:
                raise ValueError(
                    "Deployment authorization does not support shareable deployments; "
                    "disable deployment authorization or tenantless authentication",
                )
            if not (
                LANGSMITH_DEPLOYMENT_AUTH_ENDPOINT
                and LANGSMITH_TENANT_ID
                and LANGSMITH_HOST_PROJECT_ID
            ):
                raise ValueError(
                    "Deployment authorization requires a data-plane auth endpoint, "
                    "tenant ID, and deployment ID",
                )
            self._deployment_id = str(UUID(LANGSMITH_HOST_PROJECT_ID))
            if UUID(self._deployment_id).int == 0:
                raise ValueError(
                    "Deployment authorization requires a nonzero deployment ID",
                )
            self._base_url = LANGSMITH_DEPLOYMENT_AUTH_ENDPOINT

    def _get_cache_key(self, headers):
        """Generate cache key from authentication headers"""
        relevant_headers = tuple((name, value) for name, value in headers if value is not None)
        return str(hash(relevant_headers))

    async def authenticate(
        self,
        conn: HTTPConnection,
    ) -> tuple[AuthCredentials, BaseUser] | None:
        headers = [
            ("Authorization", conn.headers.get("Authorization")),
            ("X-Tenant-Id", conn.headers.get("x-tenant-id")),
            ("X-Api-Key", conn.headers.get("x-api-key")),
            ("X-Service-Key", conn.headers.get("x-service-key")),
            ("Cookie", conn.headers.get("cookie")),
            ("X-User-Id", conn.headers.get("x-user-id")),
        ]
        if not any(h[1] for h in headers):
            raise AuthenticationError("Missing authentication headers")

        if self._deployment_id:
            tenant_id = conn.headers.get("x-tenant-id")
            if tenant_id and tenant_id != LANGSMITH_TENANT_ID:
                raise AuthenticationError("Invalid tenant ID")
            headers[1] = ("X-Tenant-Id", LANGSMITH_TENANT_ID)

        # Check cache first
        cache_key = self._get_cache_key(headers)
        if cached_entry := await self._cache.get(cache_key):
            return cached_entry["credentials"], cached_entry["user"]

        async with auth_client(base_url=self._base_url) as auth:
            if self._deployment_id:
                res = await auth.get(
                    f"/v1/platform/host-projects/{self._deployment_id}/auth",
                    headers=[h for h in headers if h[1] is not None],
                )
            elif not LANGSMITH_AUTH_VERIFY_TENANT_ID and not conn.headers.get(
                "x-api-key",
            ):
                # when LANGSMITH_AUTH_VERIFY_TENANT_ID is false, we allow
                # any valid bearer token to pass through
                # api key auth is always required to match the tenant id
                res = await auth.get(
                    "/auth/verify",
                    headers=[h for h in headers if h[1] is not None],
                )
            else:
                res = await auth.get(
                    "/auth/public",
                    headers=[h for h in headers if h[1] is not None],
                )
            if self._deployment_id and res.status_code in (400, 404):
                raise AuthenticationError("Deployment authorization failed")
            elif self._deployment_id and 500 <= res.status_code < 600:
                raise HTTPException(status_code=503, detail="Service Unavailable")
            elif res.status_code == 401:
                raise AuthenticationError("Invalid token")
            elif res.status_code == 403:
                raise AuthenticationError("Forbidden")
            else:
                res.raise_for_status()
                auth_dict: AuthDict = res.json()

            if self._deployment_id and (
                auth_dict.get("authorized_deployment_id") != self._deployment_id
                or auth_dict.get("tenant_id") != LANGSMITH_TENANT_ID
            ):
                raise AuthenticationError("Deployment authorization failed")

            # If tenant id verification is disabled, the bearer token requests
            # are not required to match the tenant id. Api key requests are
            # always required to match the tenant id.
            if (LANGSMITH_AUTH_VERIFY_TENANT_ID or conn.headers.get("x-api-key")) and auth_dict[
                "tenant_id"
            ] != LANGSMITH_TENANT_ID:
                raise AuthenticationError("Invalid tenant ID")

        credentials = AuthCredentials(["authenticated"])
        user = StudioUser(auth_dict.get("user_id"), is_authenticated=True)
        user.ls_user_id = auth_dict.get("ls_user_id")

        # Cache the result
        self._cache.set(cache_key, AuthCacheEntry(credentials=credentials, user=user))

        return credentials, user
