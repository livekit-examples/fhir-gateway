# Roadmap

Planned work that isn't started yet. Each item says what's wrong today and what done looks like.

## Manage EHRs without a config file

**Today.** The EHR list is TOML text: `ehrs.toml` locally, and on a platform the same text in the `EHRS_TOML` secret (a Sensitive variable on Vercel). Every change has the same costs:

- It replaces the whole file and needs a redeploy, even for one scope or a new client id.
- Vercel keeps no history of the variable, so there's no record of who changed what, or of the previous value.
- Client secrets live in separate variables (`EHR_<ID>_CLIENT_SECRET` or `client_secret_env`), so adding an EHR touches two places.
- Only someone with the Vercel CLI and project access can change it.

**Done looks like.** EHRs are added, changed, and turned off at runtime, without a redeploy:

- An admin API (and later a UI) behind its own credential, separate from `SERVICE_API_KEY`.
- EHRs stored in a database that's the system of record, likely Postgres (Neon or Prisma Postgres on Vercel, any Postgres under Docker): versioned rows with history, constraints such as one default, and backups. Not Redis, which holds tokens the gateway can afford to lose (users sign in again); losing the EHR list stops every sign-in. The gateway caches the list in memory briefly, so sign-in doesn't query the database each time.
- Client secrets encrypted with `FERNET_KEYS` and never returned by the API.
- The same checks `load_ehrs` runs today, applied on every write.
- An audit line for every change, naming who made it, never the secret.
- Removing an EHR still signs its users out, and turning one off still keeps their tokens (`ehr_unavailable`).
- A migration path: import an existing `ehrs.toml` once.
