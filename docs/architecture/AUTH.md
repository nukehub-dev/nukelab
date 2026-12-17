# NukeLab Authentication and Authorization

NukeLab uses a dual authentication strategy: **local username/password** for development and **OAuth 2.0 / OIDC** for production. Both paths produce an asymmetrically signed JWT that the RBAC system consumes.

## Local authentication flow

```
Browser
  |
  v
React login form
  |
  v
POST /api/auth/login
  |
  v
FastAPI
  |
  +---> bcrypt password verification
  |
  +---> Generate EdDSA-signed JWT
        |
        v
      Client stores access token + refresh token
        |
        v
      Subsequent requests send Authorization: Bearer <token>
```

Local auth is controlled by `AUTH_MODE=local` or `AUTH_MODE=both`. The dev admin account is auto-created when `DEV_MODE=true`.

## OAuth / OIDC authentication flow

```
Browser
  |
  v
React app redirects to OAuth provider
  |
  v
OAuth provider (Keycloak, Auth0, Okta, Authentik, etc.)
  |
  v
Provider redirects to /api/auth/oauth/callback
  |
  v
FastAPI validates authorization code + PKCE
  |
  v
When an ID token was issued and a JWKS endpoint is known, the ID token's
signature, issuer, audience, expiry, and nonce are verified against the
provider JWKS and failures are rejected (fail-closed); with no JWKS endpoint
it warns and falls back to authenticated userinfo. Email-based account
linking requires the `email_verified` claim; `users.oauth_provider` stores
the real issuer/provider identifier.
  |
  v
FastAPI fetches user info and issues local JWT
  |
  v
Client stores tokens and uses them for API calls
```

OAuth configuration supports OIDC Discovery via `OAUTH_DISCOVERY_URL`, or manual endpoint configuration. PKCE is enabled by default.

## Account recovery and email verification

`POST /api/auth/password-reset/request` is enumeration-safe (identical
response whether or not an account exists, rate-limited) and emails a
single-use, expiring, hashed token (`account_tokens`, delivery by the
celery-worker's `send_account_email` task after commit; delivery failure never
changes the response). `POST /api/auth/password-reset/confirm` consumes the
token, sets the password, and revokes the user's refresh tokens and
access-token cutoff. Admins can issue a reset for a user
(`POST /api/users/{id}/password-reset`, reason required, email-only delivery).
Email verification uses the same token shape (`/auth/email-verification/*`,
and re-verification issued on email change); verification status is
informational and never gates login.

## TOTP two-factor authentication

Users may enroll an authenticator app (`POST /auth/2fa/enroll|confirm`,
`GET /auth/2fa/status`, `DELETE /auth/2fa` with current-password or live-code
confirmation): the secret is stored Fernet-encrypted, and eight single-use
recovery codes are shown once and stored as SHA-256 hashes. Password login
for an enrolled user returns a five-minute purpose-scoped pending token
instead of a session; `POST /auth/2fa/verify` exchanges a fresh code (replayed
steps rejected) or an unused recovery code for the full token pair, and is
rate-limited. `AUTH_REQUIRE_2FA_FOR_ADMINS=true` extends this to
`ADMIN_ACCESS` users: password login without confirmed TOTP returns a
setup-required pending challenge that must enroll and confirm before a session
is issued (never a lockout), and voluntary disable is blocked for admins while
the policy is on. The OAuth callback path is not TOTP-gated in this release;
OAuth-only accounts disable with a live TOTP code instead of a password.

## JWT design

Access tokens are signed with **EdDSA (Ed25519)**. Key pairs are stored in a Docker named volume mounted at `/run/user-secrets`.

- `JWT_EXPIRE_MINUTES` controls access token lifetime (default 15 minutes).
- Platform refresh tokens are hashed and stored in the PostgreSQL
  `refresh_tokens` table; OAuth provider refresh tokens are encrypted with a key
  derived from `JWT_SECRET` and stored in the user's `security` data.
- Redis holds the access-token denylist and revocation cutoffs, not the refresh
  tokens. `USER_AUTH_DENYLIST_FAIL_CLOSED=true` causes requests to fail if Redis
  is unavailable.

## RBAC overview

Roles are predefined and map to a permission matrix. Super admins can customize
role permissions through the persisted `role_permissions` override; individual
users do not have permission override fields.

| Role | Typical access |
|---|---|
| `super_admin` | Full system access (`*`), including cross-user server access |
| `admin` | Full user, server, environment, plan, volume, workspace and credit management, plus cross-owner batch-job read/cancel/reconcile; cross-user NukeIDE access still requires `servers:access_others` |
| `moderator` | User read/create/update, full server/catalog/quota management, cross-owner batch-job grants, audit read; the `/admin/jobs` console additionally requires `ADMIN_ACCESS`; cannot delete users, impersonate, or mint cross-user NukeIDE tokens |
| `support` | User read, server read-all and own-server writes, cross-owner batch-job read plus own-job writes (`/admin/jobs` additionally requires `ADMIN_ACCESS`), credit grants, volume/workspace read-all and own writes; no cross-user server access by default |
| `user` | Own servers, volumes, workspaces and jobs; read public environments/plans; own credits/analytics |
| `guest` | Own server/volume read only; no automatic expiry job |

## Permission examples

```
users:read              - View user list and profiles
users:create            - Create users
users:update            - Update users, including enable/disable
users:delete            - Permanently delete users
servers:read_own        - View own servers
servers:write_own       - Start/stop/edit/delete own servers
servers:read_all        - View all servers
servers:write_all       - Manage all server records
servers:access_others   - Mint a NukeIDE access token for another user's server
jobs:read_own           - View and inspect own batch jobs
jobs:write_own          - Submit and cancel own batch jobs
jobs:read_all           - View sanitized batch jobs across owners
jobs:write_all          - Cancel and reconcile batch jobs across owners
jobs:access_others      - Cross-owner batch-job access (implies read-all)
environment:create      - Create environment templates
environment:update      - Verify or revoke environment revisions
plan:update             - Edit plans, subject to the last-usable-plan guard
operations:read_all     - View recovery operations
operations:manage_all   - Reconcile recovery operations with proof
audit:read              - View audit logs
admin:access            - Open the administration area
```

API-token scopes are a separate vocabulary (`servers:read`, `servers:start`,
`servers:stop`, `servers:delete`, `servers:manage`, `volumes:read`,
`volumes:manage`, `jobs:read`, `jobs:submit`, `jobs:cancel`, etc.) defined in
`app/api/tokens.py` (mirrored by the frontend token scope list). Owner batch-job
routes accept scoped tokens; admin job routes remain JWT-only. A token request must
satisfy both its scopes and the owner's RBAC permissions.

## NukeIDE container access

Each user container runs nginx on port 8080; its `auth_request` subrequest is
handled by the local Go auth sidecar on port 8081, which validates the
short-lived server token before forwarding to the Theia IDE.

```
User Request ---> Traefik ---> NukeIDE Container :8080
                                     |
                                     v
                             +---------------+
                             |  nginx proxy  |
                             |  auth_request |
                             |  /auth        |
                             +-------+-------+
                                     |
                                     v
                             +---------------+
                             |  auth sidecar |
                             |    :8081      |
                             +-------+-------+
                                     |
                                     v
                             +---------------+
                             |    Theia      |
                             +---------------+
```

The backend issues and audits server tokens, but does not validate every
container request. The sidecar validates the RS256 signature locally with the
mounted public key. Keys live in the `nukelab-server-secrets` volume and token
lifetime defaults to 5 minutes (`SERVER_AUTH_TOKEN_TTL`). Key rotation is
operator-driven; `SERVER_AUTH_KEY_ROTATION_DAYS` is a configuration value, not
an automatic scheduler.

## CSRF protection

For requests authenticated via cookies (not Bearer tokens), the backend enforces a double-submit CSRF token:

- The client obtains a token from `GET /api/auth/csrf-token`; login itself sets
  only the session cookie.
- State-changing requests must include the same value in the `X-CSRF-Token`
  header.
- Safe methods (GET, HEAD, OPTIONS) and requests using Bearer auth are exempt.

## Authorization checks in code

Routes and services check permissions through FastAPI dependencies. The auth module loads the current user, validates the token, and exposes helper dependencies for common permission sets.

## Related documents

- [SERVER-LIFECYCLE.md](SERVER-LIFECYCLE.md) for how auth integrates with container access
- [DATA-MODEL.md](DATA-MODEL.md) for user and role entities
- [security/USER-AUTH-KEYS.md](../security/USER-AUTH-KEYS.md) for key management details
- `.env.example` for all auth-related environment variables
