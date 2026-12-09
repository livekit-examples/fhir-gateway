# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- First public release.
- SMART on FHIR sign-in for patients (standalone launch) and clinicians (EHR launch), with PKCE, token refresh and revocation.
- Several EHRs per gateway, listed in `ehrs.toml`, with profiles for Epic and Oracle Health (Cerner).
- The EHR list from `EHRS_TOML` (its text, from any platform's secrets) or a file, with the SMART Health IT sandboxes built in when none is set.
- Short-lived grants for agents, minted by the app backend with `SERVICE_API_KEY`.
- Chart reads over MCP and REST, returning trimmed summaries, plus a FHIRPath fallback.
- Filing a plain-text clinical note with `POST /v1/notes`.
- Encrypted token storage in memory or Redis, a Docker image, and a Vercel entrypoint.
- aiofhir 0.5.0, the SMART and FHIR client, vendored in `src/aiofhir` instead of installed from PyPI.
