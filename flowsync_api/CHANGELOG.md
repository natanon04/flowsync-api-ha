# FlowSync API 0.4.0

- Adds the FlowSync business API for work records, evidence, inspection, inventory, calibration, history, and export.
- Adds a per-pump estimate based on read-only Home Assistant history. Missing batch, calibration, binding, or history keeps the estimate unavailable.
- Keeps the existing add-on slug and options. In-place updates use the same repository. When reinstalling, restore the FlowSync API app from a Home Assistant backup to recover its options.
- Keeps device commands disabled.

Before upgrading, check the add-on and PostgreSQL backups and apply the two database migrations in order as described in the [documentation](DOCS.md). After upgrading, check `GET /healthz` and the authenticated read endpoints before using the app with household data.
