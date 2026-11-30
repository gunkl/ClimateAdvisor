# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue or pull request.

Use GitHub's private vulnerability reporting: open the repository's **Security** tab, choose **Report a vulnerability**,
and describe what you found, how to reproduce it, and what it lets someone do. Only the maintainer sees the report, and
it can be turned into a private advisory and a fix without exposing users first.

You can expect an acknowledgement within a few days and a fix or a decision as soon as the maintainer can make one.
This is a one-person hobby project, so there is no formal timeline or bounty.

## Supported versions

Only the latest release (or the latest prerelease, when it is newer) is supported. Please update before reporting, and
say which version you tested.

## Scope

Climate Advisor is a Home Assistant custom integration. In scope: the integration in `custom_components/climate_advisor/`,
its dashboard and API endpoints, and this repository's GitHub Actions workflows. Problems in Home Assistant itself or in
other integrations belong to those projects.
