"""The private PostgreSQL 18 server for the punch card: create, start, stop, migrate, connect.

Everything lives in one owner-only folder outside the repo (CARDS_HOME, default ~/.content-agents):
  pg/            the database files
  secrets.json   one password per role, mode 600
  logs/          the server's log, one file per weekday
  profile.json, agents.json, rules/, skills/    this creator's settings and instructions (see profile.py, launcher.py)
  store/, clips/, media/, backups/              saved words, every version of every clip, fetched videos, backups
  .s.PGSQL.*     the socket. The server does not listen on the network at all.
"""
import json
import os
from pathlib import Path
import secrets
import subprocess

import psycopg
from psycopg import sql

BIN = Path(os.environ.get("CARDS_PG_BIN") or "/Applications/Postgres.app/Contents/Versions/18/bin")   # CI points it at its own PostgreSQL 18
MIGRATIONS = Path(__file__).parent / "migrations"
LOGINS = ("cards_agent", "cards_listener", "cards_telegram", "cards_publisher", "cards_admin")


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


def earlier_admin(names) -> str | None:
    """The admin's login in a database from before 0009_admin_role.sql, which renames it: the one login of ours with another name."""
    extra = sorted({n for n in names if n.startswith("cards_") and n not in (*LOGINS, "cards_owner")})
    if len(extra) > 1:
        raise SystemExit(f"More than one login could be the admin: {', '.join(extra)}")
    return extra[0] if extra else None


def save_secrets(changes: dict) -> None:
    """Change secrets.json in one step, readable by this user only. A value of None takes the key away."""
    pw = {k: v for k, v in (passwords() | changes).items() if v is not None}
    part = home() / "secrets.json.part"
    fd = os.open(part, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(pw, f, indent=1)
    part.replace(home() / "secrets.json")


def rename_secrets() -> None:
    """Save the admin's password under cards_admin, once its login has that name."""
    pw = passwords()
    if "cards_admin" not in pw and (old := earlier_admin(pw)):
        save_secrets({"cards_admin": pw[old], old: None})


def roles(admin_as: str | None = None) -> None:
    """Create the logins and an empty database if they are not there. admin_as: the admin's login under its earlier name, for a
    backup from before 0009_admin_role.sql; a database that still has that login keeps it until the migration renames it."""
    rename_secrets()
    pw = passwords()
    with connect("postgres", "postgres") as con:
        have = {r[0] for r in con.execute("select rolname from pg_roles")}
        names = {role: role for role in LOGINS} | {"cards_admin": admin_as or earlier_admin(have) or "cards_admin"}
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
    """Build the two small Mac programs that clips need, again whenever their source changed."""
    folder = home() / "bin"
    folder.mkdir(mode=0o700, exist_ok=True)
    for source in (Path(__file__).parents[1] / "media" / "mac").glob("*.swift"):
        text, mark = source.read_text(), folder / f"{source.stem}.source"
        if (folder / source.stem).exists() and mark.exists() and mark.read_text() == text:
            continue
        subprocess.run(["/usr/bin/swiftc", "-O", str(source), "-o", str(folder / source.stem)], check=True, capture_output=True)
        mark.write_text(text)


def migrate() -> list[str]:
    """Create what is missing, then apply each new migration in its own transaction."""
    roles()
    done = []
    with connect("postgres") as con:
        con.execute("create table if not exists public.migrations (name text primary key, applied_at timestamptz default now())")
        have = {r[0] for r in con.execute("select name from public.migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.name in have:
                continue
            with con.transaction():
                con.execute(f.read_text())
                con.execute("reset role")
                con.execute("insert into public.migrations (name) values (%s)", [f.name])
            done.append(f.name)
    return done


def pending() -> list[str]:
    with connect("postgres") as con:
        have = {r[0] for r in con.execute("select name from public.migrations")}
    return [f.name for f in sorted(MIGRATIONS.glob("*.sql")) if f.name not in have]
