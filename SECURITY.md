# Security policy

Report suspected vulnerabilities through the repository's private vulnerability
reporting feature when available. If unavailable, open an issue requesting a
private reporting channel without including exploit details, credentials or data.
Do not publish secrets in logs or reproduction fixtures.

The current public main and reviewed changes targeting it are the supported
security scope. Legacy live-account components in old Git history are unsupported.
This edition submits no orders. Dashboards bind loopback and are read-only;
authentication and secure transport must be supplied before any remote exposure.

Keep data outside source, inspect downloaded configurations, and retain storage,
ownership, lease, checksum and causality gates. Report the affected commit,
minimal synthetic reproduction and observed impact. Dependency audits and the
public-boundary scanner complement manual review; neither certifies safety.
