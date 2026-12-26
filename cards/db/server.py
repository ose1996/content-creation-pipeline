"""The private PostgreSQL 18 server for the punch card: create, start, stop, migrate, connect.

Everything lives in one owner-only folder outside the repo (CARDS_HOME, default ~/.content-agents):
  pg/            the database files
  secrets.json   one password per role, mode 600
  logs/          the server's log, one file per weekday
  profile.json, agents.json, rules/, skills/    this creator's settings and instructions (see profile.py, launcher.py)
  store/, clips/, media/, backups/              saved words, every version of every clip, fetched videos, backups
  .s.PGSQL.*     the socket. The server does not listen on the network at all.
"""
import difflib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

import psycopg
from psycopg import sql

BIN = Path(os.environ.get("CARDS_PG_BIN") or "/Applications/Postgres.app/Contents/Versions/18/bin")   # CI points it at its own PostgreSQL 18
MIGRATIONS = Path(__file__).parent / "migrations"
FUNCTIONS = Path(__file__).parent / "functions"
LAST = ("views.sql", "triggers.sql", "grants.sql")        # applied after the functions, in this order
BASELINE = "0001_baseline.sql"
BEFORE_BASELINE = ("0001_punch_card.sql", "0002_listener.sql", "0003_groundwork.sql", "0004_second_look_overlap.sql", "0005_food_and_titles.sql",
                   "0006_dates_and_openings.sql", "0007_footage_labels.sql", "0008_plan_counts_as_change.sql", "0009_admin_role.sql",
                   "0010_inference_log.sql", "0011_neutral_words.sql", "0012_telegram.sql")
LOGINS = tuple(json.loads((Path(__file__).parent / "logins.json").read_text()))   # ADR-0008


def home() -> Path:
    return Path(os.environ.get("CARDS_HOME") or Path.home() / ".content-agents")


def port() -> int:
    return int(os.environ.get("CARDS_PORT") or 5544)


def passwords() -> dict:
    return json.loads((home() / "secrets.json").read_text())


def connect(role: str, db: str = "cards", **kw) -> psycopg.Connection:
    con = psycopg.connect(host=str(home()), port=port(), user=role, password=passwords()[role], dbname=db,
                          connect_timeout=5, autocommit=True, **kw)
    if db == "cards":
        con.execute("set search_path = cards")
    return con


def _env() -> dict:
    return {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LC_ALL": "C"}


def running() -> bool:
    return subprocess.run([BIN / "pg_ctl", "-D", home() / "pg", "status"], env=_env(), capture_output=True).returncode == 0


def start() -> None:
    if running():
        return
    # The server must not inherit our output pipes, or whoever started us would wait for it forever.
    done = subprocess.run([BIN / "pg_ctl", "-D", home() / "pg", "-w", "-t", "30", "-l", home() / "logs/startup.log", "start"],
                          env=_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if done.returncode:
        raise SystemExit(f"The database did not start. See {home() / 'logs'}")


def stop() -> None:
    if running():
        subprocess.run([BIN / "pg_ctl", "-D", home() / "pg", "-w", "-m", "fast", "stop"], env=_env(), check=True,
                       capture_output=True)


def create() -> None:
    """Make the folder, the passwords and an empty server. Does nothing to one that already exists."""
    h = home()
    h.mkdir(mode=0o700, parents=True, exist_ok=True)
    h.chmod(0o700)
    (h / "logs").mkdir(mode=0o700, exist_ok=True)
    secret = h / "secrets.json"
    if not secret.exists():
        if (h / "pg").exists():
            raise SystemExit(f"{h / 'pg'} exists but {secret} is missing. Restore it; nothing was changed.")
        fd = os.open(secret, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({r: secrets.token_urlsafe(32) for r in ("postgres", *LOGINS)}, f, indent=1)
    if (h / "pg" / "PG_VERSION").exists():
        return
    r, w = os.pipe()  # initdb reads the password from the pipe, so it never appears in the process list
    os.write(w, passwords()["postgres"].encode() + b"\n")
    os.close(w)
    try:
        subprocess.run([BIN / "initdb", "-D", h / "pg", "-U", "postgres", "-A", "scram-sha-256", f"--pwfile=/dev/fd/{r}",
                        "-E", "UTF8", "--locale=C"], env=_env(), check=True, capture_output=True, pass_fds=(r,))
    finally:
        os.close(r)
    with open(h / "pg" / "postgresql.conf", "a") as f:
        f.write(f"""
# content-agents
listen_addresses = ''
port = {port()}
unix_socket_directories = '{h}'
unix_socket_permissions = 0700
max_connections = 30
logging_collector = on
log_directory = '{h / "logs"}'
log_filename = 'postgres-%a.log'
log_rotation_age = 1d
log_truncate_on_rotation = on
log_statement = 'none'
log_min_error_statement = panic
""")


def save_secrets(changes: dict) -> None:
    """Change secrets.json in one step, readable by this user only. A value of None takes the key away."""
    pw = {k: v for k, v in (passwords() | changes).items() if v is not None}
    part = home() / "secrets.json.part"
    fd = os.open(part, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(pw, f, indent=1)
    part.replace(home() / "secrets.json")


def roles() -> None:
    """Create the logins and an empty database if they are not there."""
    pw = passwords()
    with connect("postgres", "postgres") as con:
        have = {r[0] for r in con.execute("select rolname from pg_roles")}
        names = {role: role for role in LOGINS}
        if "cards_owner" not in have:
            con.execute("create role cards_owner nologin")
        for role, name in names.items():
            if name not in have:
                con.execute(sql.SQL("create role {} login password {}").format(sql.Identifier(name), sql.Literal(pw[role])))
        if not con.execute("select 1 from pg_database where datname = 'cards'").fetchone():
            con.execute("create database cards owner cards_owner")
            con.execute("revoke all on database cards from public")
            for name in names.values():
                con.execute(sql.SQL("grant connect on database cards to {}").format(sql.Identifier(name)))


def helpers() -> None:
    """On a Mac, build the optional check that asks the Mac's own player, again whenever its source changed. Nothing needs it (ADR-0011)."""
    folder = home() / "bin"
    folder.mkdir(mode=0o700, exist_ok=True)
    if sys.platform != "darwin" or not Path("/usr/bin/swiftc").exists():
        return
    for source in (Path(__file__).parents[1] / "media" / "mac").glob("*.swift"):
        text, mark = source.read_text(), folder / f"{source.stem}.source"
        if (folder / source.stem).exists() and mark.exists() and mark.read_text() == text:
            continue
        subprocess.run(["/usr/bin/swiftc", "-O", str(source), "-o", str(folder / source.stem)], check=True, capture_output=True)
        mark.write_text(text)


def migrate(upto: str | None = None) -> list[str]:
    """Create what is missing, apply each new migration in its own transaction, then every function file (ADR-0012). upto: stop
    after that migration, before any function file."""
    roles()
    done = []
    with connect("postgres") as con:
        con.execute("create table if not exists public.migrations (name text primary key, applied_at timestamptz default now())")
        have = {r[0] for r in con.execute("select name from public.migrations")}
        if have and BASELINE not in have:
            reach_baseline(con, have)
            have.add(BASELINE)
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in have:
                continue
            with con.transaction():
                con.execute(f.read_text())
                con.execute("reset role")
                con.execute("insert into public.migrations (name) values (%s)", [f.name])
            done.append(f.name)
            if f.name == upto:
                return done                                  # tables only: the function files may need later migrations
        functions(con)
        with con.transaction():
            about = json.loads((Path(__file__).parent / "logins.json").read_text())
            con.execute("delete from cards.logins where not (name = any(%s))", [list(about)])
            for name, a in about.items():
                con.execute("""insert into cards.logins values (%s, %s, %s)
                               on conflict (name) do update set about = excluded.about, decides_as = excluded.decides_as""",
                            [name, a["for"], a.get("decides_as")])
        from cards.creator import pack                       # the pack reads the profile, which lives in this module's home
        pack.sync(con)
    return done


def functions(con) -> None:
    files = sorted(f for f in FUNCTIONS.glob("*.sql") if f.name not in LAST) + [FUNCTIONS / n for n in LAST]
    with con.transaction():
        con.execute("set local check_function_bodies = off")
        con.execute("set local role cards_owner")
        # Only what the files hold: an old function, or an old version of one, does not stay. Triggers and views go with them.
        con.execute("""do $$ declare f regprocedure; begin
                         for f in select p.oid from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'cards' loop
                           execute format('drop function %s cascade', f);
                         end loop; end $$""")
        for f in files:
            con.execute(f.read_text())
        con.execute("reset role")


def reach_baseline(con, have: set) -> None:
    """A database made by the migrations before the baseline is marked as at it, once it is shown to be the same as a new one."""
    if not set(BEFORE_BASELINE) <= have:
        raise SystemExit(f"This database is older than the baseline: bring it to {BEFORE_BASELINE[-1]} with an earlier version first")
    mine, new = schema(tables_only=True), reference_schema()
    if mine != new:
        diff = "\n".join(list(difflib.unified_diff(new, mine, "a new database", "this one", lineterm="", n=1))[:60])
        raise SystemExit(f"This database differs from the baseline, so it was not marked. Nothing else changed.\n{diff}")
    con.execute("insert into public.migrations (name) values (%s)", [BASELINE])


def schema(tables_only: bool = False) -> list[str]:
    """The schema as pg_dump writes it. tables_only: without functions, views, triggers and grants, which setup rebuilds."""
    out = subprocess.run([str(BIN / "pg_dump"), "-h", str(home()), "-p", str(port()), "-U", "postgres", "-s", "-n", "cards", "cards"],
                         env={**_env(), "PGPASSWORD": passwords()["postgres"]}, capture_output=True, text=True, check=True).stdout
    lines = [line for line in out.splitlines() if not line.startswith(("\\restrict", "\\unrestrict"))]     # a random key per dump
    if not tables_only:
        return lines
    blocks, keep = [[]], True
    for line in lines:
        if line.startswith("-- Name: "):
            keep = line.split("; Type: ")[1].split(";")[0] not in ("FUNCTION", "ACL", "TRIGGER", "VIEW")
            blocks.append([])
        # Settings, spacing, the "--" around each heading and the closing line fall under whichever object came before.
        if keep and line.strip() and line != "--" and not line.startswith(("SET ", "-- PostgreSQL database dump")):
            blocks[-1].append(line)
    # pg_dump orders some objects by when they were made, so the same tables can come in another order: each object is kept whole, sorted.
    return [line for block in sorted(blocks) for line in block]


def reference_schema() -> list[str]:
    """The tables of a new database made from the baseline, in a server of its own that is gone afterwards."""
    before = os.environ.get("CARDS_HOME")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        os.environ["CARDS_HOME"] = tmp
        try:
            create()
            start()
            migrate(upto=BASELINE)
            return schema(tables_only=True)
        finally:
            stop()
            if before is None:
                del os.environ["CARDS_HOME"]
            else:
                os.environ["CARDS_HOME"] = before


def pending() -> list[str]:
    with connect("postgres") as con:
        have = {r[0] for r in con.execute("select name from public.migrations")}
    return [f.name for f in sorted(MIGRATIONS.glob("*.sql")) if f.name not in have]
