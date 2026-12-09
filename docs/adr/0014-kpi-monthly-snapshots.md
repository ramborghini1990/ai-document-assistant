# ADR 0014: monthly snapshots for the deadline KPI trend

- Date: 2026-12-08
- Status: accepted (scope confirmed with the user on 2026-12-08)

## Context
The deadline cards should show the change since last month. The past cannot be recomputed from the `deadlines` table:
a new sync overwrites `due_date`, deactivation has no time stamp, and clearing the registry removes the rows' meaning. A
figure rebuilt from today's rows would look exact and be invented.

## Decision
Store what was observed. One row per tenant and calendar month in `kpi_snapshots` (SQLite and PostgreSQL, under
row-level security, copied by the SQLite to PostgreSQL migration): observation day, active, overdue, due within 30 days.
A later observation of the same month replaces an earlier one; an older one never replaces a newer one.

- **Who observes:** opening the *Avvisi* page, and the scheduled alert run (worker and command line) for each tenant it
  serves. A dry run observes nothing, and neither does a command line run with `--today`, which would file today's counts
  under a chosen month. A failed observation is logged and never stops an alert.
- **Trend:** today's counts minus the snapshot of the previous calendar month (`app/services/dashboard.py`), as whole
  numbers, never percentages. Without a snapshot of that month there is no delta; an older month is not used instead.
- **Display:** the three deadline cards, with the day the comparison was observed. The counters of the document page
  describe the session, not history, and get no delta.

## Consequences
- The first delta appears in the month after the first observation.
- The compared day is the last one observed that month, not necessarily its last day; the card names it.
- A tenant with no active deadline is not served by the scheduled run; its zero is observed only if the page is opened.
- A `viewer` opening the page writes this one row: it holds counts the viewer may read and takes no input from them.
- Counts only, no names or dates of obligations, so removing a document needs no change to past snapshots.
- The API's dashboard endpoint does not return the trend yet.

## Alternatives considered
- Reconstructing history from deadlines and review events: not possible without deactivation times (see Context).
- Event sourcing the deadline registry: far more than three numbers need.
- One row per day: more history than any screen shows; can be added if a chart needs it.
