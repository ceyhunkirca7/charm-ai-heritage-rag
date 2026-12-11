"""
manage_users.py — create and manage CHaRM-AI accounts from the command line

Admin accounts can only be created here, never from the web page.

Usage (from the project root):
    .\\venv\\Scripts\\python.exe scripts/manage_users.py add-admin <username>
    .\\venv\\Scripts\\python.exe scripts/manage_users.py add-user <username>
    .\\venv\\Scripts\\python.exe scripts/manage_users.py list
    .\\venv\\Scripts\\python.exe scripts/manage_users.py set-password <username>
    .\\venv\\Scripts\\python.exe scripts/manage_users.py set-role <username> admin|user
    .\\venv\\Scripts\\python.exe scripts/manage_users.py set-quota <username> <size>|default [--chunks N]
    .\\venv\\Scripts\\python.exe scripts/manage_users.py delete <username> [--yes]
    .\\venv\\Scripts\\python.exe scripts/manage_users.py purge-guests

Passwords are typed at a hidden prompt, never as an argument, so they do not end up in the
shell history. --password-stdin reads one from standard input instead (for scripts).
Changing a password or role, or deleting an account, signs it out everywhere at once.

set-quota changes how much one user or guest may upload to their own documents, e.g.
"set-quota zeynep 5GB". Without --chunks, the chunk limit grows with the space in the same
ratio as the role's default limits. "default" goes back to the limits in .env (QUOTA_*).
The uploaded documents of deleted accounts are removed by the web app (when it starts, and
every 15 minutes while it runs), because only the app may open their vector database.
"""
import argparse
import getpass
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from dotenv import load_dotenv

load_dotenv(os.path.join(ROOT, ".env"))  # USER_DATA_DIR may be set there

import auth  # noqa: E402  (needs the path and .env above)
import workspaces  # noqa: E402


def workspaces_db_path():
    return os.path.join(auth.user_data_dir(), "workspaces.db")


def read_password(args, prompt="Password"):
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    while True:
        first = getpass.getpass(f"{prompt}: ")
        second = getpass.getpass(f"{prompt} (again): ")
        if first == second:
            return first
        print("The passwords do not match, try again.", file=sys.stderr)


def format_time(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def describe_space(user, workspace_store):
    """'320 MB / 1 GB' for the account's own documents ('*' marks a limit set with set-quota)."""
    if user.is_admin:
        return "-"   # admins work with the main database
    quota = workspaces.account_quota(workspace_store, user.id, user.role)
    used = workspace_store.usage(user.id)
    text = f"{workspaces.format_size(used.bytes)} / {workspaces.format_size(quota.max_bytes)}"
    return text + " *" if quota.custom else text


def print_users(users, workspace_store):
    if not users:
        print("No accounts yet.")
        return
    print(f"{'USERNAME':<34}{'ROLE':<8}{'CREATED':<18}{'LAST SIGN-IN':<18}{'EXPIRES':<18}DOCUMENTS")
    spaces = [describe_space(user, workspace_store) for user in users]
    for user, space in zip(users, spaces):
        print(f"{user.username:<34}{user.role:<8}{format_time(user.created_at):<18}"
              f"{format_time(user.last_login_at):<18}{format_time(user.expires_at):<18}{space}")
    if any(space.endswith("*") for space in spaces):
        print("* limit set with set-quota")


def set_quota(user, size, chunks, workspace_store):
    if user.is_admin:
        raise auth.AuthError("no_quota_for_admins",
                             "Admins have no document limit: their uploads go to the main database.")
    default = workspaces.default_quota(user.role)
    if size.strip().lower() == "default":
        workspace_store.clear_quota(user.id)
        print(f"'{user.username}' has the default limits again: {workspaces.format_size(default.max_bytes)} "
              f"of files and {default.max_chunks:,} chunks.")
        return
    try:
        max_bytes = workspaces.parse_size(size)
    except ValueError as e:
        raise auth.AuthError("invalid_size", str(e))
    if chunks is not None and chunks < 1:
        raise auth.AuthError("invalid_size", "--chunks must be at least 1.")
    if chunks is None:  # the same ratio of chunks to space as the role's default limits
        chunks = max(1, round(default.max_chunks * max_bytes / default.max_bytes))
    workspace_store.set_quota(user.id, max_bytes, chunks)
    quota = workspaces.account_quota(workspace_store, user.id, user.role)
    print(f"Limits for '{user.username}': {workspaces.format_size(quota.max_bytes)} of files, "
          f"{quota.max_chunks:,} chunks, at most {workspaces.format_size(quota.max_file_bytes)} per file.")
    used = workspace_store.usage(user.id)
    if used.bytes > quota.max_bytes or used.chunks > quota.max_chunks:
        print("Note: they already use more than this. Nothing is deleted, but they cannot add "
              "documents until they delete some.")


def build_parser():
    parser = argparse.ArgumentParser(description="Create and manage CHaRM-AI accounts.")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, role in (("add-admin", "admin"), ("add-user", "user")):
        cmd = sub.add_parser(name, help=f"create a new {role} account")
        cmd.add_argument("username")
        cmd.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
        cmd.set_defaults(role=role)

    sub.add_parser("list", help="list all accounts")

    cmd = sub.add_parser("set-password", help="change an account's password (signs it out everywhere)")
    cmd.add_argument("username")
    cmd.add_argument("--password-stdin", action="store_true", help="read the password from standard input")

    cmd = sub.add_parser("set-role", help="make an account admin or user (signs it out everywhere)")
    cmd.add_argument("username")
    cmd.add_argument("role", choices=auth.ACCOUNT_ROLES)

    cmd = sub.add_parser("set-quota", help="change how much a user or guest may upload to their own documents")
    cmd.add_argument("username")
    cmd.add_argument("size", help="total size of their files, e.g. 500MB or 5GB (a plain number is MB); "
                                  "'default' for the limits in .env")
    cmd.add_argument("--chunks", type=int, help="chunk limit (default: grows with the size)")

    cmd = sub.add_parser("delete", help="delete an account")
    cmd.add_argument("username")
    cmd.add_argument("--yes", action="store_true", help="do not ask for confirmation")

    sub.add_parser("purge-guests", help="delete guest accounts whose 24 hours are over")
    return parser


def main(argv=None, store=None, workspace_store=None):
    args = build_parser().parse_args(argv)
    store = store or auth.UserStore(auth.users_db_path())
    # Only the documents and limits database: the vector database is opened by the web app alone
    workspace_store = workspace_store or workspaces.WorkspaceStore(workspaces_db_path())

    try:
        if args.command in ("add-admin", "add-user"):
            auth.validate_username(args.username)  # fail before asking for a password
            user = store.create_user(args.username, read_password(args), role=args.role)
            print(f"Created {user.role} account '{user.username}'.")

        elif args.command == "list":
            print_users(store.list_users(), workspace_store)

        elif args.command == "set-password":
            user = store.get_by_username(args.username)
            if user is None:
                raise auth.AuthError("unknown_user", f"There is no account named '{args.username}'.")
            store.set_password(user.username, read_password(args, "New password"))
            print(f"Password changed for '{user.username}'. Their open sessions were signed out.")

        elif args.command == "set-role":
            before = store.get_by_username(args.username)
            user = store.set_role(args.username, args.role)  # raises if the account does not exist
            if before.role == args.role:
                print(f"'{user.username}' is already {user.role}.")
            else:
                print(f"'{user.username}' is now {user.role}. Their open sessions were signed out.")

        elif args.command == "set-quota":
            user = store.get_by_username(args.username)
            if user is None:
                raise auth.AuthError("unknown_user", f"There is no account named '{args.username}'.")
            set_quota(user, args.size, args.chunks, workspace_store)

        elif args.command == "delete":
            user = store.get_by_username(args.username)
            if user is None:
                raise auth.AuthError("unknown_user", f"There is no account named '{args.username}'.")
            if not args.yes:
                answer = input(f"Delete {user.role} account '{user.username}'? This cannot be undone. [y/N] ")
                if answer.strip().lower() not in ("y", "yes", "e", "evet"):
                    print("Nothing was deleted.")
                    return 0
            documents = 0 if user.is_admin else workspace_store.usage(user.id).documents
            store.delete_user(user.id)
            print(f"Deleted '{user.username}'.")
            if documents:
                print(f"Their {documents} uploaded document(s) are deleted by the web app: within 15 minutes "
                      "while it runs, otherwise when it starts.")
            if user.is_admin and store.count_admins() == 0:
                print("Note: there is no admin account left. Create one with add-admin.")

        elif args.command == "purge-guests":
            removed = store.purge_expired_guests()
            print(f"Deleted {len(removed)} expired guest account(s).")

    except auth.AuthError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
