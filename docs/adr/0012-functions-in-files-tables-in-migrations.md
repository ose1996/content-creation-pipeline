# ADR-0012: Functions live in their own files; migrations change tables

**TL;DR:** Every function and view is in one file per subject, only its current version, and is written again at each setup. Migrations
hold only tables and data. Everything up to 0012 is one baseline.

**Status:** accepted, 2026-12-26

**Context.** Each change to a function copied the whole function into a new migration, so the SQL grew to 3,980 lines with three copies of
`do_punch`, and the current version of anything had to be searched for.

**Decision.**
- `cards/db/functions/*.sql` hold every function, view, trigger and grant, current version only. Setup applies them after the migrations,
  in one transaction: it first drops every function in the schema (and the triggers and views with them), so an old function or an old
  version of one never stays. `grants.sql` runs last and takes every permission away before giving the ones it lists.
- `cards/db/migrations/` hold tables, columns, constraints and data changes, never a function body. A migration that changes a function's
  arguments needs nothing more: the old version is dropped at the next setup.
- `0001_baseline.sql` is the schema as of 0012. A database made before is compared with it, tables, constraints, indexes and sequences
  only, before anything is changed. If they match it is marked as at the baseline and the later migrations follow; otherwise setup stops,
  shows the difference and changes nothing. A database part of the way to 0012 is refused: it is brought to 0012 by an earlier version
  first.
- The tests check that the functions in a new database are exactly the ones in the files.

**Consequences.** A function change is a normal diff of one file. History of a function is in git, not in the migrations.
