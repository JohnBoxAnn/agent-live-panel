# Security policy

## Report a vulnerability

Please report security issues privately through the repository's **Security → Report a vulnerability** form (GitHub Security Advisories). Do not include bearer tokens, access tokens, raw private conversations or other sensitive data in a public issue.

Include the affected version, a short description, reproduction steps using synthetic data, and any suggested mitigation. We review reports on a best-effort basis; no bug bounty is offered.

## Supported versions

Security fixes are considered for the latest published release.

## Security model and known boundaries

Agent Live Panel is a local, single-user Windows application. It binds only to `127.0.0.1` and shares one bearer token between local readers and writers. It is not designed for multi-user hosting, public network exposure or per-Agent authorization. The DSH plugin now restricts authenticated requests to loopback endpoints and does not automatically start the panel for any other address.

`AGENT_PANEL_HOME` and local state files are trusted data. Do not share `write_token.txt`, `panel.sqlite3`, renderer state files or local logs. Panel messages are public summaries supplied by their publishers; the protocol rejects known private fields but does not automatically remove secrets from free-form text. Never publish credentials or raw private model/tool data.

The Windows executable is not code-signed, so Windows SmartScreen may warn on first run. Verify the SHA-256 value from the same GitHub Release before running a downloaded binary.
