#!/usr/bin/env python3
"""A small web GUI for updating Basil Capture on the Pi, instead of SSH.

Shows the current branch and commit, lists the branches it can see, and offers
fetch / checkout / pull / restart. That is the whole feature set: it exists so
"try the other branch on the real hardware" is three taps on a phone rather
than finding a laptop.

Run as its own systemd service, separate from the capture service, so a crash
here can never stop scans - and so restarting the scanner from this page
doesn't restart the thing serving the page.

Security, because this does change what code the Pi runs:

  - A token is REQUIRED. With no `web_admin.token` in config.yaml the service
    refuses to start rather than coming up unprotected.
  - Every git call is a list of arguments to subprocess, never a shell string,
    so nothing typed in a browser can become a command.
  - A branch name is only accepted if it is in the list git itself just
    reported. That is an allowlist of real refs, not a pattern to outsmart.
  - The session cookie is HttpOnly and SameSite=Strict, and every action also
    carries the token in its POST body, so another site can't drive this one.

It is still a LAN tool with one shared password: keep it on a network you
trust, and don't forward the port.
"""
import hmac
import html
import json
import os
import subprocess
import sys
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import yaml

# Derive the repo from where this file lives, so the service works whatever
# the checkout is called and whoever owns it - the unit file's paths and the
# real ones have drifted before.
PI_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(PI_DIR)

GIT_TIMEOUT = 120          # a pull over a slow link, not a hung one
DEFAULT_SERVICE = "basil-capture"
COOKIE = "basil_admin"


class CommandError(Exception):
    """A command the page ran came back non-zero."""


def run(args, cwd=REPO, timeout=GIT_TIMEOUT):
    """Run a command as a list of arguments. Never a shell string."""
    try:
        p = subprocess.run(args, cwd=cwd, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True)
    except subprocess.TimeoutExpired:
        raise CommandError(f"{args[0]} timed out after {timeout}s")
    except OSError as e:
        raise CommandError(f"{args[0]}: {e}")
    if p.returncode != 0:
        raise CommandError(p.stdout.strip() or f"{args[0]} failed "
                                               f"({p.returncode})")
    return p.stdout.strip()


def git(*args):
    return run(["git", *args])


# ------------------------------------------------------------------ repo state

def branches():
    """Every branch git can see, local and on origin, deduplicated.

    This doubles as the allowlist for checkout: a name that isn't here is not
    accepted, so there is nothing to sanitise.
    """
    # Full refnames, not %(refname:short): git shortens
    # refs/remotes/origin/HEAD to plain "origin", which would otherwise show
    # up as a branch you could try to check out.
    out = git("for-each-ref", "--format=%(refname)",
              "refs/heads", "refs/remotes/origin")
    names = []
    for line in out.splitlines():
        ref = line.strip()
        if ref == "refs/remotes/origin/HEAD":
            continue
        for prefix in ("refs/heads/", "refs/remotes/origin/"):
            if ref.startswith(prefix):
                short = ref[len(prefix):]
                break
        else:
            continue
        if short and short not in names:
            names.append(short)
    return sorted(names)


def local_only():
    """Branches that exist here but not on origin.

    Usually the leftovers of a merged PR whose branch was deleted on GitHub.
    They stay switchable - a branch made on the Pi would be unreachable
    otherwise - but the page says which they are, so nobody waits for an
    update that is never coming.
    """
    try:
        here = {r.strip()[len("refs/heads/"):]
                for r in git("for-each-ref", "--format=%(refname)",
                             "refs/heads").splitlines() if r.strip()}
        there = {r.strip()[len("refs/remotes/origin/"):]
                 for r in git("for-each-ref", "--format=%(refname)",
                              "refs/remotes/origin").splitlines() if r.strip()}
    except CommandError:
        return set()
    return here - there


def dirty():
    """Modified tracked files, which an update would fight over.

    Untracked files are deliberately not counted: config.yaml and venv/ are
    ignored, but a stray log or scratch script shouldn't block an update, and
    git itself refuses a checkout that would overwrite an untracked file - so
    that case still surfaces, as the error from git.
    """
    return bool(git("status", "--porcelain", "--untracked-files=no"))


def state():
    """Everything the page shows about the checkout."""
    info = {"repo": REPO, "error": None}
    try:
        info["branch"] = git("rev-parse", "--abbrev-ref", "HEAD")
        info["commit"] = git("log", "-1", "--format=%h %s")
        info["when"] = git("log", "-1", "--format=%cr")
        info["dirty"] = dirty()
        info["branches"] = branches()
        info["local_only"] = local_only()
        try:
            counts = git("rev-list", "--left-right", "--count",
                         "@{upstream}...HEAD").split()
            info["behind"], info["ahead"] = int(counts[0]), int(counts[1])
        except (CommandError, IndexError, ValueError):
            # No upstream set: not an error, just nothing to compare against.
            info["behind"] = info["ahead"] = None
    except CommandError as e:
        info["error"] = str(e)
        info.setdefault("branches", [])
        info.setdefault("local_only", set())
    return info


def service_log(service, lines=40):
    try:
        return run(["journalctl", "-u", service, "-n", str(lines),
                    "--no-pager"], timeout=20)
    except CommandError as e:
        return f"(could not read the log: {e})"


# ---------------------------------------------------------------------- actions

def do_fetch(cfg):
    return "Fetched: " + (git("fetch", "--prune", "origin") or "already current")


def do_checkout(cfg, branch):
    if branch not in branches():
        raise CommandError(f"Unknown branch {branch!r}")
    if dirty():
        raise CommandError("Tracked files have uncommitted changes. "
                           "Sort them out over SSH first.")
    local = git("for-each-ref", "--format=%(refname:short)", "refs/heads")
    if branch in local.splitlines():
        git("checkout", branch)
    else:
        git("checkout", "-b", branch, "--track", f"origin/{branch}")
    return f"Now on {branch}. Restart the scanner to run it."


def do_pull(cfg):
    if dirty():
        raise CommandError("Tracked files have uncommitted changes. "
                           "Sort them out over SSH first.")
    # --ff-only so this can never invent a merge commit on the Pi.
    out = git("pull", "--ff-only")
    if "up to date" in out.lower():
        return out
    return f"{out}\nRestart the scanner to run it."


def do_restart(cfg):
    service = cfg["service"]
    # -n so it fails loudly instead of hanging on a password prompt that
    # nobody is there to answer. See the README for the sudoers line.
    run(["sudo", "-n", "systemctl", "restart", service], timeout=30)
    return f"Restarted {service}"


ACTIONS = {
    "fetch": lambda cfg, form: do_fetch(cfg),
    "pull": lambda cfg, form: do_pull(cfg),
    "restart": lambda cfg, form: do_restart(cfg),
    "checkout": lambda cfg, form: do_checkout(cfg, form.get("branch", [""])[0]),
}


# ------------------------------------------------------------------------- page

STYLE = """
:root { color-scheme: dark; }
body { margin:0; padding:1.5rem; font:16px/1.5 system-ui,sans-serif;
       background:#5A3A4E; color:#fff; }
main { max-width:40rem; margin:0 auto; }
h1 { font-size:1.5rem; margin:0 0 1rem; }
.card { background:#3A2130; border-radius:12px; padding:1rem 1.25rem;
        margin-bottom:1rem; }
dl { display:grid; grid-template-columns:auto 1fr; gap:.25rem 1rem; margin:0; }
dt { color:#C9B8C4; } dd { margin:0; word-break:break-word; }
button, select { font:inherit; padding:.6rem 1rem; border-radius:999px;
                 border:0; }
button { background:#fff; color:#3A2130; font-weight:600; cursor:pointer; }
button.secondary { background:#8E6C88; color:#fff; }
select { width:100%; background:#5A3A4E; color:#fff; margin-bottom:.75rem; }
form { display:inline; }
.row { display:flex; gap:.5rem; flex-wrap:wrap; }
.msg { background:#6FB06B; color:#13240f; }
.err { background:#C0392B; color:#fff; }
.warn { color:#C98A2C; }
.hint { color:#C9B8C4; font-size:14px; margin:-.5rem 0 1rem; }
pre { background:#2a1824; padding:.75rem; border-radius:8px; overflow:auto;
      font-size:12px; max-height:18rem; }
input[type=password] { font:inherit; padding:.6rem; border-radius:8px;
                       border:0; width:100%; margin-bottom:.75rem; }
"""


def page(body):
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Basil Capture</title><style>{STYLE}</style></head>"
            f"<body><main>{body}</main></body></html>").encode()


def login_page(message=""):
    note = f"<div class='card err'>{html.escape(message)}</div>" if message else ""
    return page(f"<h1>Basil Capture</h1>{note}"
                "<form class=card method=post action='/login'>"
                "<input type=password name=token placeholder='Token' autofocus>"
                "<button>Unlock</button></form>")


def main_page(cfg, token, message=None, error=None):
    st = state()
    out = ["<h1>Basil Capture</h1>"]
    if message:
        out.append(f"<div class='card msg'><pre>{html.escape(message)}</pre></div>")
    if error:
        out.append(f"<div class='card err'><pre>{html.escape(error)}</pre></div>")
    if st["error"]:
        out.append(f"<div class='card err'>{html.escape(st['error'])}</div>")
        return page("".join(out))

    drift = ""
    if st["behind"]:
        drift = f" <span class=warn>· {st['behind']} behind origin</span>"
    elif st["ahead"]:
        drift = f" <span class=warn>· {st['ahead']} ahead of origin</span>"
    dirty = " <span class=warn>· uncommitted changes</span>" if st["dirty"] else ""

    out.append("<div class=card><dl>"
               f"<dt>Branch</dt><dd>{html.escape(st['branch'])}{drift}{dirty}</dd>"
               f"<dt>Commit</dt><dd>{html.escape(st['commit'])}</dd>"
               f"<dt>Updated</dt><dd>{html.escape(st['when'])}</dd>"
               f"<dt>Path</dt><dd>{html.escape(st['repo'])}</dd>"
               "</dl></div>")

    hidden = f"<input type=hidden name=token value='{html.escape(token)}'>"
    options = "".join(
        f"<option value='{html.escape(b)}'"
        f"{' selected' if b == st['branch'] else ''}>{html.escape(b)}"
        f"{' · local only' if b in st.get('local_only', ()) else ''}</option>"
        for b in st["branches"])
    out.append(f"<form class=card method=post action='/act'>{hidden}"
               f"<input type=hidden name=action value=checkout>"
               f"<select name=branch>{options}</select>"
               "<button>Switch branch</button></form>")

    out.append("<div class='card row'>")
    for action, label, cls in (("fetch", "Check for updates", "secondary"),
                               ("pull", "Update this branch", ""),
                               ("restart", "Restart scanner", "secondary")):
        out.append(f"<form method=post action='/act'>{hidden}"
                   f"<input type=hidden name=action value={action}>"
                   f"<button class='{cls}'>{label}</button></form>")
    out.append("</div>")
    out.append("<p class=hint>Check for updates asks GitHub what is new and "
               "changes nothing here. Update this branch brings those commits "
               "down. Switching or updating does not take effect until you "
               "restart the scanner.</p>")

    out.append("<div class=card><strong>Service log</strong><pre>"
               f"{html.escape(service_log(cfg['service']))}</pre></div>")
    return page("".join(out))


# ----------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    server_version = "BasilCaptureAdmin/1"
    cfg = {}
    _lock = threading.Lock()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers

    def _authorized(self, supplied):
        return bool(supplied) and hmac.compare_digest(supplied,
                                                      self.cfg["token"])

    def _cookie_token(self):
        raw = self.headers.get("Cookie")
        if not raw:
            return ""
        try:
            return SimpleCookie(raw)[COOKIE].value
        except KeyError:
            return ""

    def _send(self, body, code=200, cookie=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            # SameSite=Strict is the CSRF defence; the token in each POST body
            # is the belt to its braces.
            self.send_header("Set-Cookie",
                             f"{COOKIE}={cookie}; HttpOnly; SameSite=Strict; "
                             f"Path=/; Max-Age=86400")
        self.end_headers()
        self.wfile.write(body)

    def _form(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > 64 * 1024:
            return {}
        return parse_qs(self.rfile.read(length).decode("utf-8", "replace"))

    # -- routes

    def do_GET(self):
        if self.path.split("?")[0] != "/":
            self._send(page("<h1>Not found</h1>"), 404)
            return
        if not self._authorized(self._cookie_token()):
            self._send(login_page(), 401)
            return
        self._send(main_page(self.cfg, self._cookie_token()))

    def do_POST(self):
        path = self.path.split("?")[0]
        form = self._form()
        token = form.get("token", [""])[0]

        if path == "/login":
            if not self._authorized(token):
                self._send(login_page("Wrong token."), 401)
                return
            self._send(main_page(self.cfg, token), cookie=token)
            return

        if path != "/act":
            self._send(page("<h1>Not found</h1>"), 404)
            return

        # Both must check out: the cookie proves the session, the body token
        # proves this request came from our own page.
        if not (self._authorized(self._cookie_token())
                and self._authorized(token)):
            self._send(login_page("Session expired."), 401)
            return

        action = ACTIONS.get(form.get("action", [""])[0])
        if action is None:
            self._send(main_page(self.cfg, token, error="Unknown action"), 400)
            return

        # One git operation at a time; two overlapping checkouts would be a
        # fine way to leave the Pi somewhere nobody chose.
        with self._lock:
            try:
                message, error = action(self.cfg, form), None
            except CommandError as e:
                message, error = None, str(e)
        self._send(main_page(self.cfg, token, message=message, error=error))


def load_config(path):
    with open(path) as f:
        cfg = (yaml.safe_load(f) or {}).get("web_admin") or {}
    token = str(cfg.get("token") or "")
    if len(token) < 8:
        sys.exit("web_admin.token must be set in config.yaml, 8+ characters. "
                 "Refusing to start without one - this page can change the "
                 "code the Pi runs.")
    return {
        "token": token,
        "host": cfg.get("host", "0.0.0.0"),
        "port": int(cfg.get("port", 8088)),
        "service": cfg.get("service", DEFAULT_SERVICE),
    }


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Basil Capture web admin")
    ap.add_argument("-c", "--config", default=os.path.join(PI_DIR, "config.yaml"))
    args = ap.parse_args()

    Handler.cfg = load_config(args.config)
    server = ThreadingHTTPServer((Handler.cfg["host"], Handler.cfg["port"]),
                                 Handler)
    print(f"Basil Capture admin on http://{Handler.cfg['host']}:"
          f"{Handler.cfg['port']}  (repo: {REPO})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
