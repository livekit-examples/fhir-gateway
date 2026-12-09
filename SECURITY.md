# Security policy

fhir-gateway holds EHR tokens and passes chart data to AI agents, so we treat security reports as a priority.

## Reporting a vulnerability

Don't open a public issue. Report it privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**. Include:

- The version or commit you tested.
- What an attacker could do, for example read another patient's record, get a FHIR token, or reuse a grant.
- Steps to reproduce it.

Never include real patient data or live credentials. Use the public [SMART Health IT launcher](https://launch.smarthealthit.org) or an EHR sandbox to reproduce the issue.

You'll get a reply within a few working days. Once a fix is released, we publish the advisory and credit the reporter, unless you ask us not to.

## Supported versions

Only the latest release gets security fixes.
