# Security policy

## Report a problem

Please do not put details of a vulnerability in a public issue.

1. On GitHub, open **Security** and choose **Report a vulnerability**, if the button is there.
2. If it is not, open an issue titled "Security contact" with no details in it. The owner will
   open a private channel.

Say which version or commit you used, what you did and what happened. Never include real tokens,
keys or private code.

## What is supported

Only the current `main` branch gets fixes.

## What matters most

- Getting NEXUS to write to a repository, branch or account outside its policy.
- Code from a scanned repository leaving the Docker sandbox.
- Text in a repository, issue or web page changing what NEXUS is allowed to do.
- Tokens or keys appearing in logs, prompts, notifications or the dashboard.
- Changing the audit log without `nexus audit-verify` noticing.
- Another website or device controlling the local API or dashboard.

## How NEXUS protects you

- The policy is plain code. A model can propose an action, never approve one.
- Secrets are kept in Windows Credential Manager and masked in logs and audit entries.
- The API and dashboard listen on this PC only, and every action needs a token.
- Repository code runs only in containers without network, host files or extra rights.
- `nexus stop` blocks every write, also after a restart.

The full threat model is in [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md).

## If a key leaks

Revoke it at the provider first, then run `uv run nexus keys delete NAME` and store the new one
with `uv run nexus keys set NAME`.
