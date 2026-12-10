# Security Policy

## Supported versions

Only the `main` branch is supported. This project is distributed as source for
self-hosted deployments; there are no maintained release branches, so security
fixes land on `main` and reach you when you pull it.

## Reporting a vulnerability

Please do **not** open a public issue for a security problem.

Report it through GitHub's private vulnerability reporting: open the repository's
**Security** tab and choose **Report a vulnerability**
(<https://github.com/Luisotee/ai-boilerplate/security/advisories/new>). This
creates a private advisory that only the maintainers can see, and is the
preferred channel.

A useful report includes:

- the affected component (client, AI API, a specific route or agent tool) and
  the commit on `main` you saw it on;
- the steps or input that trigger it, and what goes wrong;
- the impact you expect, and a suggested fix if you have one.

Please redact real secrets, API keys, phone numbers and private message content
from anything you paste; use placeholders instead.

## What to expect

We will acknowledge the report, work with you on a fix and coordinate a
disclosure date through the advisory. Once a fix is ready it lands on `main` and
the advisory is published.
