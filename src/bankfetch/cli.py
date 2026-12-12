import argparse
import copy
import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import date
from pathlib import Path

from . import __version__, checklist, db, demo, portability
from . import config as cfgmod
from .errors import BankfetchError, ConfigError
from .model import Json
from .providers import PROVIDERS
from .providers.base import ProviderInfo
from .tmpdirs import shm_dir


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _store(args: argparse.Namespace) -> cfgmod.ConfigStore:
    return cfgmod.ConfigStore(cfgmod.default_path(getattr(args, "config", None)))


def _ask_password_new() -> str:
    first = getpass.getpass("New master password: ")
    if not first:
        raise ConfigError("Empty password not allowed.")
    if getpass.getpass("Repeat master password: ") != first:
        raise ConfigError("Passwords do not match.")
    return first


def _yes(prompt: str, default: bool = True) -> bool:
    answer = input(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not answer else answer in ("y", "yes", "j", "ja")


def _ask_fields(info: ProviderInfo, bank: Json) -> None:
    if info.login:
        _err(f"{info.label}: {info.login}")
    for key, default in info.defaults.items():
        if key in ("enabled", "state") or not isinstance(default, str):
            continue
        current = bank.get(key)
        current = current if isinstance(current, str) else default
        if key in info.secret_keys:
            hint = " (Enter keeps current)" if current else ""
            bank[key] = getpass.getpass(f"{info.label} {key}{hint}: ") or current
        else:
            bank[key] = input(f"{info.label} {key} [{current}]: ").strip() or current


def cmd_init(args: argparse.Namespace) -> int:
    store = _store(args)
    first = not store.exists()
    if first:
        password = _ask_password_new()
        data = cfgmod.new_config()
    else:
        password = getpass.getpass("Master password: ")
        data = store.load(password)
    banks: Json = data["banks"]
    before = {n for n in cfgmod.BANKS if banks[n].get("enabled")}
    items = [(n, PROVIDERS[n].INFO.label) for n in cfgmod.BANKS]
    chosen = checklist.choose(items, set(before), "Banks to fetch")
    added = [n for n in cfgmod.BANKS if n in chosen - before]
    removed = [n for n in cfgmod.BANKS if n in before - chosen]
    if first:
        if not chosen:
            _err("No bank selected; add banks later with: bankfetch init")
        out = input(f"Output directory [{data['output_dir']}]: ").strip()
        if out:
            data["output_dir"] = out
    elif not added and not removed:
        _err("No changes.")
        return 0
    if removed:
        names = ", ".join(PROVIDERS[n].INFO.label for n in removed)
        if not _yes(
            f"Remove {names} from the configuration (logins and saved login state)?",
            default=False,
        ):
            return 2
        for n in removed:
            banks[n] = copy.deepcopy(PROVIDERS[n].INFO.defaults)
            banks[n]["enabled"] = False
    for n in added:
        banks[n]["enabled"] = True
        _ask_fields(PROVIDERS[n].INFO, banks[n])
    store.save(data, password)
    _err(f"Configuration saved: {store.path}")
    return 0


def _load(args: argparse.Namespace) -> tuple[cfgmod.ConfigStore, Json, str]:
    store = _store(args)
    if not store.exists():
        raise ConfigError(f"No configuration at {store.path}. Run first: bankfetch init")
    password = getpass.getpass("Master password: ")
    return store, store.load(password), password


def cmd_config_show(args: argparse.Namespace) -> int:
    _, data, _ = _load(args)
    shown = data if args.reveal else cfgmod.redact(data)
    print(json.dumps(shown, indent=2, ensure_ascii=False))
    return 0


def cmd_config_get(args: argparse.Namespace) -> int:
    _, data, _ = _load(args)
    node: object = data["banks"] if "." in args.key else data
    for part in args.key.split("."):
        if not isinstance(node, dict) or part not in node:
            raise ConfigError(f"Unknown key: {args.key}")
        node = node[part]
    print(node if isinstance(node, str) else json.dumps(node, indent=2, ensure_ascii=False))
    return 0


def cmd_config_set(args: argparse.Namespace) -> int:
    store, data, password = _load(args)
    key = args.key.split(".")[1] if "." in args.key else args.key
    value = args.value
    if value is None:
        value = (
            getpass.getpass(f"{args.key}: ")
            if key in cfgmod.SECRET_KEYS
            else input(f"{args.key}: ")
        )
    cfgmod.set_value(data, args.key, value)
    store.save(data, password)
    return 0


def cmd_config_edit(args: argparse.Namespace) -> int:
    editor = (
        os.environ.get("EDITOR")
        or os.environ.get("VISUAL")
        or shutil.which("vi")
        or shutil.which("nano")
    )
    if not editor:
        raise ConfigError(
            "No editor found ($EDITOR not set, no vi/nano, e.g. in the container). "
            "Change single values: bankfetch config set <bank>.<key> [value]"
        )
    store, data, password = _load(args)
    fd, tmp = tempfile.mkstemp(dir=shm_dir(), prefix="bankfetch-", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        subprocess.run([*editor.split(), tmp], check=True)  # noqa: S603
        try:
            edited = json.loads(Path(tmp).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid JSON, nothing saved: {exc.msg}") from exc
        store.save(cfgmod.normalize(edited), password)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return 0


def cmd_passwd(args: argparse.Namespace) -> int:
    store, data, _ = _load(args)
    store.save(data, _ask_password_new())
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    from .runner import run_fetch

    return run_fetch(args)


def _out_dir(args: argparse.Namespace) -> str:
    return (
        getattr(args, "output_dir", None)
        or cfgmod.output_dir_override()
        or str(cfgmod.DEFAULTS["output_dir"])
    )


def _counts(rows: list[portability.ExportRow]) -> None:
    width = max((len(r.account) for r in rows), default=0)
    for r in rows:
        print(f"{r.account.ljust(width)}  total {r.total}")


def cmd_export_csv(args: argparse.Namespace) -> int:
    with closing(db.connect_readonly(_out_dir(args))) as conn:
        _counts(portability.export_csv(conn, Path(args.dir).expanduser()))
    return 0


def cmd_account_list(args: argparse.Namespace) -> int:
    with closing(db.connect_readonly(_out_dir(args))) as conn:
        for a in db.list_accounts(conn):
            span = f"{a['first']}..{a['last']}" if a["first"] else "-"
            print(f"{a['id']}\t{a['name']}\t{a['rows']}\t{span}\t{a['description']}")
    return 0


def cmd_account_describe(args: argparse.Namespace) -> int:
    with closing(db.connect_existing(_out_dir(args))) as conn:
        db.describe_account(conn, args.id, args.text)
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve, serve_stdio

    (serve_stdio if args.stdio else serve)(_out_dir(args), args.rules_dir)
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    out = Path(_out_dir(args)).expanduser()
    target = db.db_path(out)
    if target.exists():
        exc = BankfetchError(f"{target} already exists; delete it first to write the demo data.")
        exc.exit_code = 1
        raise exc
    with closing(db.connect(out)) as conn:
        demo.build(conn, date.today(), demo.DEFAULT_SEED)
    _err(f"Demo database written: {target}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path of the encrypted configuration (env: BANKFETCH_CONFIG)",
    )
    parser = argparse.ArgumentParser(prog="bankfetch", description=__doc__, parents=[common])
    parser.add_argument("--version", action="version", version=f"bankfetch {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "init", parents=[common], help="create or update the configuration (pick banks)"
    )
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("config", parents=[common], help="show/change the configuration")
    csub = p.add_subparsers(dest="config_command", required=True)
    c = csub.add_parser("show", parents=[common], help="show the configuration without secrets")
    c.add_argument("--reveal", action="store_true", help="include secrets in plain text")
    c.set_defaults(func=cmd_config_show)
    c = csub.add_parser("get", parents=[common], help="print one value in plain text: <bank>.<key>")
    c.add_argument("key")
    c.set_defaults(func=cmd_config_get)
    c = csub.add_parser("set", parents=[common], help="set a value: <bank>.<key> [value]")
    c.add_argument("key")
    c.add_argument("value", nargs="?")
    c.set_defaults(func=cmd_config_set)
    c = csub.add_parser("edit", parents=[common], help="edit the configuration in $EDITOR")
    c.set_defaults(func=cmd_config_edit)

    p = sub.add_parser("passwd", parents=[common], help="change the master password")
    p.set_defaults(func=cmd_passwd)

    p = sub.add_parser("fetch", parents=[common], help="fetch transactions and update the database")
    p.add_argument("banks", nargs="*", metavar="BANK", help=" ".join(cfgmod.BANKS))
    p.add_argument("--full", action="store_true", help="re-fetch the complete history")
    p.add_argument("--since", metavar="YYYY-MM-DD", help="force a start date")
    p.add_argument(
        "--debug", action="store_true", help="redacted HTTP trace to stderr and last-run.log"
    )
    p.set_defaults(func=cmd_fetch)

    out = argparse.ArgumentParser(add_help=False)
    out.add_argument(
        "--output-dir",
        default=argparse.SUPPRESS,
        help="directory holding bankfetch.db (env: BANKFETCH_OUTPUT_DIR)",
    )

    p = sub.add_parser("account", parents=[common], help="list/describe accounts")
    asub = p.add_subparsers(dest="account_command", required=True)
    c = asub.add_parser("list", parents=[common, out], help="list accounts")
    c.set_defaults(func=cmd_account_list)
    c = asub.add_parser(
        "describe", parents=[common, out], help="set the free-text description of an account"
    )
    c.add_argument("id", help="<bank>/<slug>, see 'account list'")
    c.add_argument("text")
    c.set_defaults(func=cmd_account_describe)

    p = sub.add_parser("export", parents=[common], help="export the database")
    esub = p.add_subparsers(dest="export_command", required=True)
    c = esub.add_parser("csv", parents=[common, out], help="write one CSV per account")
    c.add_argument("dir")
    c.set_defaults(func=cmd_export_csv)

    p = sub.add_parser("mcp", parents=[common, out], help="serve the database over MCP")
    p.add_argument(
        "--stdio",
        action="store_true",
        help="speak MCP on stdin/stdout instead of HTTP (no token needed)",
    )
    p.add_argument(
        "--rules-dir",
        default=os.environ.get("BANKFETCH_RULES_DIR") or None,
        help="writable directory for categorization.db; enables the categorization write tools"
        " (env: BANKFETCH_RULES_DIR)",
    )
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("demo", parents=[common, out], help="write a fictional demo database")
    p.set_defaults(func=cmd_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except BankfetchError as exc:
        _err(f"Error: {exc}")
        return exc.exit_code
    except (KeyboardInterrupt, EOFError):
        _err("Aborted.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
