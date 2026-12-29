# Accounts and sign-in (step 4 of the control plan)

Until now the API knew one kind of caller: a service holding an API key. That is right for the
Home Assistant publisher and for scripts, and wrong for people. This step adds **user
accounts**: a person signs in with an email and a password, gets a session token, and everything
they save or plan belongs to them alone.

## What exists

| Endpoint | Who | What it does |
|---|---|---|
| `POST /v1/auth/register` | anyone, **only if** `WATTMAGENT_ALLOW_SIGNUP=true` | create an account (email, password) |
| `POST /v1/admin/users` | the service API key | create an account without open sign-up |
| `POST /v1/admin/users/{id}/disable` or `/enable` | the service API key | switch an account off or on; disabling ends its sessions |
| `POST /v1/auth/login` | anyone | email and password in, a session token out |
| `POST /v1/auth/logout` | signed-in user | ends this session |
| `GET /v1/me` | signed-in user | who am I |
| `POST /v1/me/password` | signed-in user | change the password; every *other* session ends |
| `DELETE /v1/me` | signed-in user | delete the account, its sessions and its household (needs the password) |
| `PUT` / `GET /v1/me/household` | signed-in user | save, check and read the household file (TOML, at most 32 KB) |
| `POST /v1/plans`, `/replan`, the `/v1/ui/*` routes | a user **or** an API key | as before; a user's plans are theirs alone |

A signed-in call carries `Authorization: Bearer <token>`. If an `Authorization` header is sent,
only it counts: a bad token is a 401 even if a valid `X-API-Key` comes with it.

```
curl -X POST $URL/v1/auth/login -H 'content-type: application/json' \
     -d '{"email":"anna@example.de","password":"..."}'
curl $URL/v1/me -H "Authorization: Bearer $TOKEN"
```

## What it guarantees (each point has a test)

- **Passwords** are hashed with scrypt (standard library, per-password salt, parameters stored
  with the hash so they can be raised later). They are never stored, logged or returned. A
  password must be 12 to 128 characters, not on a short list of common ones, not one repeated
  character, and must not contain the email's name.
- **Sessions** are 256-bit random tokens, shown once; only a SHA-256 of the token is stored, so
  a copy of the database cannot sign anyone in. They expire (`WATTMAGENT_SESSION_TTL_H`, default
  12 hours). Too many open sessions for one user are cleared rather than piling up.
- **No hint who exists.** Wrong password, unknown email, malformed email, locked and disabled
  accounts all give the same 401 "invalid email or password". An unknown email still costs one
  password check, so timing does not tell either.
- **Lockout.** After `WATTMAGENT_MAX_LOGIN_FAILURES` (5) wrong passwords in a row the account
  is locked for `WATTMAGENT_LOGIN_LOCK_S` (15 minutes), even against the right password. A
  right password resets the count.
- **Per-address limit** on sign-in and sign-up calls (`WATTMAGENT_AUTH_ATTEMPTS_PER_MIN`, 10),
  and the normal per-caller limit on everything else.
- **Isolation.** A user's plan ids, idempotency keys and household are scoped to them. Another
  user, or an API key, asking for someone else's plan gets the same 404 as for a plan that never
  existed.
- **The household you save is checked** with the parser the planner uses, so a file that would
  break planning is refused when it is saved (422 with the reason), and nothing is stored.
- **Security events are logged** (user id and a fixed reason, never the email or password).

## Setting it up

```
WATTMAGENT_ACCOUNTS_FILE=/home/app/data/accounts.sqlite3   # leave out: kept in memory, lost on restart
WATTMAGENT_ALLOW_SIGNUP=false                              # true only if anyone may register
```

Create the first user with the service key:

```
curl -X POST $URL/v1/admin/users -H "X-API-Key: $KEY" -H 'content-type: application/json' \
     -d '{"email":"anna@example.de","password":"a long passphrase"}'
```

## What it does not do yet (be honest about these)

- **No email verification, no password reset, no two-factor sign-in.** A user who forgets their
  password needs the operator (delete and re-create, or a future reset step).
- **The per-address limit trusts the address the server sees.** Behind a reverse proxy that is the
  proxy's address unless the proxy is configured to pass the client address on and the server to
  trust it. Until then the limit is shared by everyone behind the proxy. The per-account lockout
  does not have this problem. TLS must be terminated at the proxy: a token or password sent over
  plain HTTP can be read.
- **A saved household is stored but not yet used by the planner or the control loop.** `/v1/plans`
  still plans with the service's own household file. Connecting each user's household and
  devices to the loop is the next step (the dashboard and the per-user runner).
- **No roles beyond "user" and "the service key"**, and no organisations or shared households.
- SQLite: one host. Not for several replicas (see `docs/production-checklist.md`).
- Sessions cannot be listed or revoked one by one from the API; sign-out ends the current one,
  and a password change ends the rest.
- Account storage has only been exercised in tests, not by real people.
