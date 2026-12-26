# ADR-0008: The database guards itself, and login names are kept in one place

**TL;DR:** An owner role that can't log in owns everything. Each part of the system logs in as its own role and changes tables only through
functions. Login names and what they stand for are in one constants file, never typed into the code that checks them.

**Status:** accepted, 2026-12-26

**Context.** The system runs on one Mac, and the database only listens on a private socket. The logins aren't there to keep people out: they
keep each part of the system to its own job, so an agent with a bug can't write what isn't its to write. The login names were typed out in
functions and in Python, so renaming one meant finding every copy.

**Decision.**
- `cards_owner` owns every table and function and cannot log in. Migrations run as the database superuser and hand everything to it.
- Each part has its own login: agents (only with a run token), the listener, Telegram, the publisher and the admin. No login can write a
  table; functions are the only way in, and each checks who is calling by the login, never by what the caller says.
- `cards/db/logins.json` lists every login and what it is for; a login the admin decides through also names where the decision came
  from (`decides_as`: the terminal or Telegram). Setup copies it into the `logins` table. `owner_via()` reads the table, and Python reads
  the file.

**Consequences.** A new way for the admin to decide (another app) is one line in the constants file and its permissions, not an edit to
every function. The checks stay in the database, where no caller can skip them.
