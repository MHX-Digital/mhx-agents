# Security policy

## Supported versions

The `agent-architecture-kit` `1.1.0rc1` engineering preview is the current
release for security triage. Include the exact version and commit in your
report. Reports against older snapshots help establish whether an issue still
affects the current release. See the [releases page](https://github.com/MHX-Digital/mhx-agents/releases)
for the latest available fixes.

## Reporting a vulnerability

Sign in to GitHub and choose **Report a vulnerability** on the
[repository's advisories page](https://github.com/MHX-Digital/mhx-agents/security/advisories).
GitHub sends the report privately to authorized maintainers. If you cannot use
the form, email the [organization contact](mailto:contato@mhxdigital.com) with
the subject `MHX Agents security contact request`. Include only the repository
name and how to reach you. Share technical details after a maintainer confirms
a restricted channel. Keep vulnerability details out of public issues, pull
requests, and comments.

In the confirmed private channel, include the affected version or commit,
client and operating system if relevant, expected and observed behavior,
impact and preconditions, and a minimal reproduction using fictional data.
Remove tokens, credentials, personal data and proprietary repository contents.

## Triage and disclosure

Repository maintainers acknowledge reports through the agreed private channel,
confirm affected versions, assess severity and exposure, and coordinate a fix
and regression check. Maintainers coordinate disclosure with the reporter and
publish fix information or an advisory when appropriate. Timing depends on
severity, reproducibility, and the availability of a fix.

The kit supplies repository guardrails. Keep operator rules and decision state
outside agent-writable areas, rely on client and OS permissions for isolation,
and validate the installed client hooks before using them. See
[standing development policy](docs/DEVELOPMENT_POLICY.md) and [privacy](PRIVACY.md).
