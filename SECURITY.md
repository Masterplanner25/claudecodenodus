# Security Policy

## Supported versions

Only the current `master`. This is an evaluation project with no releases.

## What it protects, and how

- **A draft is published only when a person approves it.** The approval API has **no
  login**: any program on your machine can call it. It listens on 127.0.0.1 and refuses
  requests a web page could have sent (a foreign `Origin` or `Host`). Put authentication in
  front before exposing it to a network.
- **Files are written only under the workspace's `output/`.**
- **The agent fetches only public web pages**, since search results choose the URLs. It
  checks a name before connecting, so one that changes its address in between is not caught.
- **`run_code` runs in a locked-down container** with no network. The workflow itself is
  granted no network or subprocess access; tools do that work from Python.

## Before reporting: what is by design

- **A fetched page can try to instruct the model.** Nothing stops a page from saying
  "ignore the question". The draft is what a person then reviews.
- **Questions, findings and drafts go to the model and search providers you configure**, and
  stay on disk in the workspace.

A way to publish without an approval, write outside `output/`, reach a private address, or
get out of the container is a vulnerability: please report it.

## Reporting a vulnerability

Please **do not** open a public GitHub issue. Use
[private vulnerability reporting](https://github.com/Masterplanner25/claudecodenodus/security/advisories/new).

Include a description, steps to reproduce, and the potential impact.

A vulnerability in [Nodus](https://github.com/Masterplanner25/Nodus),
[nodus-approvals](https://github.com/Masterplanner25/nodus-approvals),
[nodus-llm](https://github.com/Masterplanner25/nodus-llm) or
[nodus-retry](https://github.com/Masterplanner25/nodus-retry) belongs to that repository.
