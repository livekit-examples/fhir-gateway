# Profiles

A profile holds one EHR's differences from plain SMART on FHIR R4, so the rest of the code has no vendor branches. An EHR's `profile` in `ehrs.toml` picks one; the default is `generic`.

| | `generic` | `epic` | `cerner` (Oracle Health) |
| --- | --- | --- | --- |
| Tested | SMART Health IT launcher | Epic sandbox | not yet |
| Discovery | `{base}/.well-known/smart-configuration` | standard | standard |
| Search | as given | drops `_sort` | adds a far `lt` bound to an Appointment search that has only `ge` |
| Paging | `next` links | `next` links | `next` links |

Use `generic` for any other EHR until it shows a difference.

## Adding a profile

Add one when an EHR needs something the others don't: its SMART configuration at another path, a search parameter it rejects, or paging without `next` links.

1. Subclass `ServerProfile` in `src/aiofhir/profiles/`, overriding only what differs:
   - `discovery_paths(base)`: the SMART configuration URLs to try, in order.
   - `adapt_search(resource, params)`: rewrite search parameters on the way out.
   - `next_page(params, received)`: the parameters for the next page when a response has no `next` link, or `None` to stop.
2. Export it from `src/aiofhir/profiles/__init__.py`.
3. Add its name to `PROFILES` in `src/fhir_gateway/config.py`, and to the `profile` row in [docs/ehrs](../ehrs/README.md#the-file).
4. Test it in `tests/aiofhir/test_profiles.py` (search changes), `test_discovery.py` (paths) or `test_client.py` (paging). `TenantProfile` in `tests/aiofhir/helpers.py` is a worked example of the paging and discovery hooks.

For example, an EHR that rejects `_sort` and serves its SMART configuration from a second path:

```python
from collections.abc import Mapping, Sequence

from aiofhir.profiles.base import ServerProfile


class AcmeProfile(ServerProfile):
    def discovery_paths(self, base: str) -> list[str]:
        return [*super().discovery_paths(base), f"{base.rstrip('/')}/smart/configuration"]

    def adapt_search(
        self, resource: str, params: Mapping[str, Sequence[str]]
    ) -> dict[str, list[str]]:
        adapted = super().adapt_search(resource, params)
        adapted.pop("_sort", None)
        return adapted
```

A profile never lists resource types or scopes. Discovery results are cached per base URL and profile class, so a new profile doesn't reuse another's cached configuration.
