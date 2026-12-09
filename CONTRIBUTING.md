# Contributing

Contributions are welcome: bug reports, EHR support, docs and code. To report a security issue, follow [SECURITY.md](SECURITY.md) instead of opening an issue.

## Set up

You need Python 3.14+, [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/). Fork the repo, then:

```bash
gh repo fork livekit-examples/fhir-gateway --clone
cd fhir-gateway
just sync
just check     # ruff, format check, mypy, pytest: what CI runs
```

Tests run offline, with SMART and FHIR mocked. To try a change against a live sandbox, run `just dev` and `just demo-rest` (see [docs/testing.md](docs/testing.md)).

## Making a change

Every change goes through a pull request.

```bash
git switch -c fix/short-description      # feat/, fix/, docs/ or chore/
just check
git add -A && git commit -m "fix(scope): short description"
git push -u origin fix/short-description
gh pr create --fill
```

CI must pass. Pull requests are squash-merged.

## Pull requests

- Add or update tests for the behavior you change.
- Add an entry under `Unreleased` in [CHANGELOG.md](CHANGELOG.md) for changes users can see. Dependabot's updates need none.
- Update the docs in the same pull request.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for the title.
- Use synthetic data only, in tests and in examples. Never commit real patient data, client secrets or tokens.

## Project rules

A change must keep these true:

- **The agent can't choose the patient.** No tool or route takes a patient id. REST refuses `patient`, `subject` and `_id`, and records naming another patient are dropped.
- **FHIR tokens never leave the server.** The agent only ever holds a grant. Tokens are stored encrypted.
- **Logs hold no tokens, grants, patient ids or clinical values.** Audit lines record the event, the outcome and a one-way user reference.
- **Reads return summaries, not raw FHIR.** A new read trims its resources in `summaries.py`.

## Releasing

Maintainers only. Bump `version` in `pyproject.toml` and move the `Unreleased` entries in `CHANGELOG.md` under the new version, in a pull request. After it merges, create the release from `main`:

```bash
gh release create v<version> --generate-notes
```

The tag builds and pushes the Docker image to `ghcr.io/livekit-examples/fhir-gateway`.
