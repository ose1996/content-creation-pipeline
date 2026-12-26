# ADR-0012: Functions live in their own files; migrations change tables

**TL;DR:** Every function and view is in one file per subject, only its current version, and is written again at each setup. Migrations
hold only tables and data. Everything up to 0012 is one baseline.

**Status:** accepted, 2026-12-26

**Context.** Each change to a function copied the whole function into a new migration, so the SQL grew to 3,980 lines with three copies of
`do_punch`, and the current version of anything had to be searched for.

**Decision.**
- `cards/db/functions/*.sql` hold every function, view, trigger and grant, current version only. Setup applies them after the migrations,
  in one transaction; they are written so that applying them again changes nothing.
- `cards/db/migrations/` hold tables, columns, constraints and data changes, never a function body.
- `0001_baseline.sql` is the schema as of 0012. A database made before is compared with the baseline (the same comparison the tests use); if
  it matches, it is marked as at the baseline, otherwise setup stops and shows the difference. Nothing is rebuilt.

**Consequences.** A function change is a normal diff of one file. History of a function is in git, not in the migrations.
