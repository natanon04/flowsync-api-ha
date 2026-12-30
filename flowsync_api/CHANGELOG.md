# FlowSync API 0.6.0

- **Run `migration_003.sql` on the `flowsync` database before updating** (adds two tables for device commands and their evidence; safe to run twice and while 0.4.1 is running).
- Reads the state of the four water pumps from Home Assistant.
- Adds device commands, off by default. Nothing is sent unless the owner turns on the `device_control_enabled` option **and** an administrator enables each command in the app. Leave both off.
- Includes the 0.5.0 backup and export options below. Existing options are unchanged.

Upgrade from 0.4.1 rehearsed with disposable data on PostgreSQL 18. Device commands have only been exercised against a simulated Home Assistant.

# FlowSync API 0.5.0 — local review candidate

- Adds options for encrypted backups and the administrator export key. All are off by default and existing options are unchanged.
- Accepts a backup folder only while it is on connected SMB/NFS storage. A disconnected share is reported as a failure and never replaced by a folder on the Home Assistant disk.
- Maps the Home Assistant `share` folder with write access for that purpose.
- No database migration. Device commands stay disabled.

Tested with fixtures on PostgreSQL 17 and 18. Real network storage on HAOS and a full restore still require validation.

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
