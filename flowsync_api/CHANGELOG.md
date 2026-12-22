# FlowSync API 0.4.1 — local review candidate

- Adds an opt-in HTTPS origin allowlist for browser access and keeps existing add-on options compatible.
- Adds administrator-controlled Web Push key initialization and key recovery safeguards, with the sender disabled by default.
- Includes the Push key in encrypted FlowSync backups when present; the separate offline restore tool refuses to replace an existing file.
- Keeps device commands disabled. Provider acceptance does not establish device notification delivery.

This candidate has been exercised with disposable databases and fixtures only. Real HAOS update, trusted HTTPS, backup recovery and iPhone Web Push still require validation; do not enable Push based on the candidate tests alone.

# FlowSync API 0.4.0

- Adds the FlowSync business API for work records, evidence, inspection, inventory, calibration, history, and export.
- Adds a per-pump estimate based on read-only Home Assistant history. Missing batch, calibration, binding, or history keeps the estimate unavailable.
- Keeps the existing add-on slug and options. In-place updates use the same repository. When reinstalling, restore the FlowSync API app from a Home Assistant backup to recover its options.
- Keeps device commands disabled.

Before upgrading, check the add-on and PostgreSQL backups and apply the two database migrations in order as described in the [documentation](DOCS.md). After upgrading, check `GET /healthz` and the authenticated read endpoints before using the app with household data.
