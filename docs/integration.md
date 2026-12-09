# Integration patterns

Several apps can use fhir-gateway in one of two ways: each app gets its own gateway, or all of them share one. Both run the same code. They differ in what the apps share.

| | One gateway per app | One shared gateway |
|---|---|---|
| Service key | One per app | One for every app |
| User ids | Separate per gateway | One namespace: apps prefix their ids |
| Token store (Redis) | One per gateway | Shared |
| Return page after sign-in | `APP_RETURN_URLS` of that gateway | Each app passes `return_url`, listed in `APP_RETURN_URLS` |
| EHR list, scopes, grant lifetime | Per app | The same for every app |
| Redirect URIs to register with each EHR | One per gateway | One |
| Clinician (EHR launch) | Per app | One app per EHR |
| Adding an app | Deploy a gateway | Add its page to `APP_RETURN_URLS` and redeploy |

## Choosing

Share one gateway for internal demos and prototypes on synthetic or sandbox data. Adding an app is a one-line config change.

Run one gateway per app when any of these is true:

- The app reads real patient data.
- The app belongs to another team or company. The shared service key mints grants for every user of every app.
- The app needs different EHRs, scopes, or a different grant lifetime.
- The app needs clinician (EHR launch) sign-in from an EHR that another app on the gateway already uses.

## One gateway per app

Each app deploys its own gateway with its own secrets (`just secrets`), Redis, `ehrs.toml`, and `APP_RETURN_URLS`. Nothing is shared, so the [README](../README.md) applies as written.

Each gateway has its own `/auth/callback`, so each `SMART_REDIRECT_URI` must be registered with every EHR it uses. Add it to the existing EHR app registration if the EHR allows several redirect URIs, or register a separate app per gateway. The [EHR guides](ehrs/README.md) cover registration.

## One shared gateway

The gateway owner gives each app backend the gateway URL and the service key. Each app then follows the flow in the [README](../README.md#in-practice), with two additions.

**Pass `return_url`.** The gateway owner lists each app's return page in `APP_RETURN_URLS`:

```bash
APP_RETURN_URLS=https://app-a.example/ehr-connected,https://app-b.example/done
```

Each app names its page on `/auth/start`, and the browser returns there after sign-in:

```bash
curl -s -o /dev/null -w '%{redirect_url}\n' -H "X-Service-Key: $KEY" \
  "$GW/auth/start?user_id=app-b:alice&return_url=https://app-b.example/done"
```

`return_url` must match an entry of `APP_RETURN_URLS` exactly; only a trailing `/` is ignored. Anything else gets `400 invalid_return_url`. Without `return_url`, the browser returns to the first entry.

When a read returns `reconnect_needed`, append `&return_url=<your page>` to its `authorize_url` before you show it to the user. Otherwise the user returns to the first entry of `APP_RETURN_URLS`.

**Prefix user ids.** All apps share one user namespace. Prefix each id with the app's name, such as `app-b:alice`, so two apps never sign in, mint grants for, or disconnect the same user by accident. The prefix is a convention: the service key can act on any user id.

What every app on a shared gateway has in common:

- **The service key.** Any app can mint a grant for any user. Rotating the key means updating every app at once.
- **The EHR list.** Every app sees the same `GET /ehrs`, with the same scopes.
- **Settings.** `GRANT_TTL_SECONDS`, `MAX_PAGES`, `FHIRPATH_ENABLED`, and the log level apply to all apps.
- **Clinician (EHR launch).** The EHR opens the launch URL in its app registration, and that URL belongs to one app. The gateway matches a launch to an `ehrs.toml` entry by `iss` alone, so a second app can't launch from the same EHR with its own registration. Give that app its own gateway.
