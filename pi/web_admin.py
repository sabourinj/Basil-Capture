#!/usr/bin/env python3
"""A small web GUI for updating Basil Capture on the Pi, instead of SSH.

Shows the current branch and commit, lists the branches it can see, and offers
fetch / checkout / pull / restart. That is the whole feature set: it exists so
"try the other branch on the real hardware" is three taps on a phone rather
than finding a laptop.

It also listens on MQTT, read-only, so the page can say what the scanner is
actually doing - which mode it is in, what it last saw, whether it came back
after the restart you just asked for. See basil_capture/mqtt_tap.py.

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
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote

import yaml

# Only needed for the MQTT panel. The page's real job is fixing a Pi that
# isn't working, so a missing paho must not be what stops it loading.
try:
    from basil_capture.mqtt_tap import MqttTap
except ImportError:                                     # pragma: no cover
    MqttTap = None

# Derive the repo from where this file lives, so the service works whatever
# the checkout is called and whoever owns it - the unit file's paths and the
# real ones have drifted before.
PI_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(PI_DIR)

GIT_TIMEOUT = 120          # a pull over a slow link, not a hung one
DEFAULT_SERVICE = "basil-capture"
COOKIE = "basil_admin"
# One-shot cookie carrying an action's outcome across the redirect that
# follows it, so the result still has somewhere to appear once the POST
# has been turned into a GET.
FLASH = "basil_flash"
# Plenty for "Now on main" or a pull's summary, and small enough that a
# surprise (a merge dump, say) can't push the header past what a browser
# or the server will take.
FLASH_MAX = 2000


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
        info["checked"] = checked_ago()
        info["check_error"] = _fetch["error"]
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
        info.setdefault("checked", checked_ago())
        info.setdefault("check_error", _fetch["error"])
    return info


def service_log(service, lines=40):
    try:
        return run(["journalctl", "-u", service, "-n", str(lines),
                    "--no-pager"], timeout=20)
    except CommandError as e:
        return f"(could not read the log: {e})"


# ---------------------------------------------------------------------- actions

# Asking GitHub what is new was a button, which meant the page you were
# looking at was as current as you had remembered to make it. It happens on
# load now, throttled: a reload is the way to force one, and the actions that
# redirect back here (and a browser's double load) don't each pay for it.
AUTO_FETCH_SEC = 30
FETCH_TIMEOUT = 10
# "at" throttles; "ok_at" is what the page reports, so a failed attempt
# can't pass itself off as a check that worked.
_fetch = {"at": 0.0, "ok_at": None, "error": None, "ever": False}


def auto_fetch():
    """Fetch if the last one has gone stale. Never raises: being unable to
    reach GitHub is worth a line on the page, not an error instead of one."""
    now = time.monotonic()
    if _fetch["ever"] and now - _fetch["at"] < AUTO_FETCH_SEC:
        return
    try:
        run(["git", "fetch", "--prune", "origin"], timeout=FETCH_TIMEOUT)
        _fetch["error"] = None
        _fetch["ok_at"] = now
    except CommandError as e:
        _fetch["error"] = str(e)
    _fetch["at"] = now
    _fetch["ever"] = True


def checked_ago():
    """How long since the last fetch, in words, or None if there wasn't one."""
    if _fetch["ok_at"] is None:
        return None
    secs = int(time.monotonic() - _fetch["ok_at"])
    if secs < 10:
        return "just now"
    if secs < 90:
        return f"{secs} seconds ago"
    return f"{secs // 60} minutes ago"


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
    return f"Now on {branch}. Restart the service to run it."


def do_pull(cfg):
    if dirty():
        raise CommandError("Tracked files have uncommitted changes. "
                           "Sort them out over SSH first.")
    # --ff-only so this can never invent a merge commit on the Pi.
    out = git("pull", "--ff-only")
    if "up to date" in out.lower():
        return out
    return f"{out}\nRestart the service to run it."


def do_restart_web(cfg):
    """Restart the web admin itself - the one thing it could not update.

    Not via systemctl: asking systemd to restart the unit you are serving
    from needs its own sudoers rule, and the client can be killed mid-job.
    The unit is Restart=on-failure, so exiting non-zero is all it takes;
    systemd brings us back after RestartSec. The exit is deferred by a
    couple of seconds so this request - and the browser's follow-up GET of
    the waiting page - are answered first.
    """
    if not os.environ.get("INVOCATION_ID"):
        # Started by hand, so nothing would bring it back.
        raise CommandError("Not running under systemd: restart it yourself.")

    def bye():
        print("Restarting on request from the web admin page", file=sys.stderr)
        sys.stderr.flush()
        # _exit, not sys.exit: we are in a thread, and a clean shutdown of a
        # server whose point is to stop serving buys nothing.
        os._exit(1)

    threading.Timer(2.0, bye).start()
    return "Restarting the web server"


def do_restart(cfg):
    service = cfg["service"]
    # -n so it fails loudly instead of hanging on a password prompt that
    # nobody is there to answer. See the README for the sudoers line.
    run(["sudo", "-n", "systemctl", "restart", service], timeout=30)
    return f"Restarted {service}"


ACTIONS = {
    "restart_web": lambda cfg, form: do_restart_web(cfg),
    "pull": lambda cfg, form: do_pull(cfg),
    "restart": lambda cfg, form: do_restart(cfg),
    "checkout": lambda cfg, form: do_checkout(cfg, form.get("branch", [""])[0]),
}


# ------------------------------------------------------------------------- page

STYLE = """
:root { color-scheme: dark; }
body { margin:0; padding:1.5rem; font:16px/1.5 system-ui,sans-serif;
       background:#5D3A50; color:#fff; }
main { max-width:40rem; margin:0 auto; }
/* A card's own title: smaller and quieter than the page's, because it
   names a group of controls rather than the page. */
h2 { font-size:.95rem; font-weight:600; letter-spacing:.03em;
     text-transform:uppercase; color:#D3D3D3; margin:0 0 .75rem; }
h1 { font-size:1.5rem; margin:0 0 1rem; display:flex; align-items:center;\n     gap:.6rem; }\n.logo { height:2.5rem; width:auto; }
.card { background:#422939; border-radius:12px; padding:1rem 1.25rem;
        margin-bottom:1rem; }
dl { display:grid; grid-template-columns:auto 1fr; gap:.25rem 1rem; margin:0; }
dt { color:#D3D3D3; } dd { margin:0; word-break:break-word; }
button, select { font:inherit; padding:.6rem 1rem; border-radius:999px;
                 border:0; }
button { background:#fff; color:#5D3A50; font-weight:600; cursor:pointer; }
button.secondary { background:#8E6C88; color:#fff; }
select { flex:1 1 12rem; min-width:0; background:#5D3A50; color:#fff; }
/* Inline so the three action buttons sit in a row; the branch picker is a
   card of its own, so it gets the dropdown and its button on one line, and
   wraps them on a narrow phone rather than overflowing. */
form { display:inline; }
form.card { display:flex; gap:.5rem; align-items:center; flex-wrap:wrap; }
/* The branch picker shares a row with Update this branch, so it is a flex
   row of its own that grows: the select takes the slack, and on a narrow
   phone the whole thing wraps instead of overflowing. */
form.picker { display:flex; gap:.5rem; align-items:center; flex-wrap:wrap;
              flex:1 1 20rem; min-width:0; }
.row { display:flex; gap:.5rem; flex-wrap:wrap; }
/* An outcome is a sentence, not a terminal dump: no inner pre box, but
   pre-wrap so git's own line breaks survive. */
.msg, .err { white-space:pre-wrap; }
/* The app's two pale fills, with the app's DARKER purple as ink rather than
   DeepPurple. The displays use DeepPurple on these, but their error title is
   large type where 4.46:1 is fine; this banner is a 16px sentence, where the
   bar is 4.5 and 4.46 misses it. Same pairing, the other end of it. */
.msg { background:#A5D6A7; color:#422939; }
.err { background:#EF9A9A; color:#422939; }
.warn { color:#FFCC80; }
.hint { color:#D3D3D3; font-size:14px; margin:-.5rem 0 1rem; }
pre { background:#32202D; padding:.75rem; border-radius:8px; overflow:auto;
      font-size:12px; max-height:18rem; }
/* flex:1 so it shares the login card's row with the Unlock button rather
   than pushing it onto a line of its own. */
a { color:#fff; }
.log { font-size:12px; font-family:ui-monospace,monospace; }
.ev { padding:.4rem 0; border-top:1px solid #5D3A50; }
.ev:first-child { border-top:0; padding-top:0; }
.evhead { color:#D3D3D3; }
/* break-all, not break-word: a payload is one long JSON token with no
   spaces to break at, and it must not push the page sideways. */
.evbody { word-break:break-all; margin-top:.1rem; }
input[type=password] { font:inherit; padding:.6rem; border-radius:8px;
                       border:0; flex:1 1 12rem; min-width:0; }
/* The two logs share one card: a tab strip, and a panel that stays closed
   until it is asked for. Closed is the default on purpose - the service log
   costs a journalctl on the Pi and the MQTT log costs a couple of hundred
   rendered messages, and neither is worth paying for on a page you opened
   to press a button. */
.tabs { display:flex; gap:.5rem; flex-wrap:wrap; }
.tab { background:#5D3A50; color:#fff; font-weight:600; }
.tab[aria-expanded=true] { background:#fff; color:#5D3A50; }
.panel { margin-top:1rem; }
.panel[hidden] { display:none; }
.panel pre { margin:0; max-height:22rem; }
"""


# Two seconds is a scan's worth of latency and about as often as a person
# glances at a phone; the handler it hits does no git and no journalctl, so
# it costs a JSON render of what is already in memory.
POLL_MS = 2000

# No framework and no build step, to keep the page's dependency list at
# "a browser". The fragments come from the server already rendered, so
# there is one copy of the formatting rather than one here and one in
# Python. A failed poll is ignored on purpose: the Pi rebooting, or this
# very service restarting itself, must leave a stale panel rather than an
# error where the panel was - the next poll puts it right.
POLL_JS = """
(function () {
  // What this page wants RIGHT NOW, re-read every tick rather than once at
  // load: the log panels open and close, and a closed one has to cost
  // nothing. The scanner panel is always live; at most one log is.
  function wanted() {
    var ids = [];
    if (document.getElementById('scanner')) ids.push('scanner');
    var open = document.querySelector('.panel:not([hidden])');
    if (open) ids.push(open.id);
    return ids;
  }
  var busy = false;
  async function tick() {
    if (busy || document.hidden) return;
    var ids = wanted();
    if (!ids.length) return;
    busy = true;
    try {
      var r = await fetch('/state?ids=' + ids.join(','), {cache: 'no-store'});
      if (r.ok) {
        var d = await r.json();
        for (var id in d) {
          var el = document.getElementById(id);
          if (el && d[id] !== null) el.innerHTML = d[id];
        }
      }
    } catch (e) { /* see above */ }
    busy = false;
  }
  // A tab opens its own panel and closes the other, so one log is on screen
  // at most, and clicking the open one closes it again - back to the state
  // the page loads in. tick() reads the result rather than being told.
  document.addEventListener('click', function (e) {
    var tab = e.target && e.target.closest && e.target.closest('.tab');
    if (!tab) return;
    var opening = tab.getAttribute('aria-expanded') !== 'true';
    var tabs = document.querySelectorAll('.tab');
    for (var i = 0; i < tabs.length; i++) {
      var mine = (tabs[i] === tab) && opening;
      tabs[i].setAttribute('aria-expanded', mine ? 'true' : 'false');
      var panel = document.getElementById(tabs[i].getAttribute('aria-controls'));
      if (panel) panel.hidden = !mine;
    }
    // Fill it now; waiting for the next beat shows an empty box first.
    if (opening) tick();
  });
  setInterval(tick, %d);
  document.addEventListener('visibilitychange', tick);
  // ?tab=mqtt or ?tab=service opens one on load - an explicit request, not
  // a default. /mqtt redirects here with it, so old bookmarks still land on
  // the log they meant.
  var want = new URLSearchParams(location.search).get('tab');
  if (want) {
    var t = document.querySelector('.tab[data-tab="' + want + '"]');
    if (t) t.click();
  }
})();
""" % POLL_MS


# The displays' logo, served from the checkout so a pull updates it here too.
# The older paths are still tried: the firmware moved into hmi/ when the two
# displays became one config, and a Pi that has not pulled since still has the
# logo under its old name.
LOGO_CANDIDATES = (os.path.join(REPO, "hmi", "basil_logo.png"),
                   os.path.join(REPO, "reterminal", "basil_logo.png"),
                   os.path.join(REPO, "indicator", "basil_logo.png"))


def logo_path():
    for path in LOGO_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def page(body, refresh=None, live=False):
    # The leaf follows the wordmark, as it does on the displays' header.
    # alt is empty on purpose: the title says "Basil Capture" right beside it,
    # so a checkout without the png loses a picture, not a word.
    head = ("<h1>Basil Capture<img src='/logo.png' class=logo alt=''></h1>"
            if logo_path() else "<h1>Basil Capture</h1>")
    meta = (f"<meta http-equiv=refresh content='{refresh}'>"
            if refresh else "")
    script = f"<script>{POLL_JS}</script>" if live else ""
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"{meta}"
            f"<title>Basil Capture</title><style>{STYLE}</style></head>"
            f"<body><main>{head}{body}</main>{script}</body></html>").encode()


def login_page(message=""):
    note = f"<div class='card err'>{html.escape(message)}</div>" if message else ""
    return page(f"{note}"
                "<form class=card method=post action='/login'>"
                "<input type=password name=token placeholder='Token' autofocus>"
                "<button>Unlock</button></form>")


def restarting_page():
    """Shown while the service is away. Ten seconds covers the unit's
    RestartSec plus a slow start; a page that arrives early just reloads."""
    return page("<div class='card msg'>Restarting the web server. This page "
                "comes back on its own in a few seconds.</div>",
                refresh="10; url=/")


def checked_line(st):
    """When GitHub was last asked, and whether it answered."""
    if st.get("check_error"):
        return ("<span class=warn>couldn't reach GitHub</span>"
                + (f" · last checked {html.escape(st['checked'])}"
                   if st.get("checked") else ""))
    return html.escape(st.get("checked") or "not yet")


def dash(value):
    """A value, or an em dash. Nothing here is guaranteed to have arrived."""
    return html.escape(str(value)) if value not in (None, "") else "&mdash;"


def ago(ts):
    """Seconds-since-the-epoch as words, for a timestamp out of a payload."""
    try:
        secs = int(time.time() - float(ts))
    except (TypeError, ValueError):
        return None
    if secs < 0:
        return None
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    return f"{secs // 3600}h ago"


def scanner_inner(tap):
    """What the scanner is doing, from the broker rather than from here.

    The whole card is about a service this one deliberately knows nothing
    about, so every line degrades to a dash: no broker, no retained state,
    or a Pi that has never run are all "we don't know", not errors.

    Inner HTML only: /state hands this back every couple of seconds and the
    page swaps it in, so the card stays current without a reload - and
    without a reload's git fetch and journalctl.
    """
    if tap is None:
        return ("<strong>Scanner</strong>"
                "<p class=hint style='margin:.5rem 0 0'>No <code>mqtt</code> "
                "section in config.yaml, so this page can't see what the "
                "scanner is doing.</p>")

    s = tap.snapshot()
    if s["error"]:
        note = f" <span class=warn>· {html.escape(s['error'])}</span>"
    elif not s["connected"]:
        note = " <span class=warn>· connecting</span>"
    else:
        note = ""

    # This is the capture service - the same one Service Control restarts -
    # reported through its MQTT birth and Last Will rather than through
    # systemd, because this page deliberately does not reach into it. Close
    # enough to call it the service's status, with one caveat worth keeping
    # in the tooltip: it is the retained value the broker last heard, so a Pi
    # that lost power reads "online" until the broker gives up on its
    # keepalive.
    if s["available"] is None:
        avail = "&mdash;"
    elif s["online"]:
        avail = "online"
    else:
        avail = "<span class=warn>offline</span>"

    seen = ago(s["at"])
    last = dash(s["last"]) + (f" <span class=hint>· {html.escape(seen)}</span>"
                              if seen else "")
    return (f"<dl><dt>Mode</dt><dd>{dash(s['mode_name'])}</dd>"
            f"<dt>Screen</dt><dd>{dash(s['status_name'])}</dd>"
            f"<dt>Last item</dt><dd>{last}</dd>"
            f"<dt>Queued</dt><dd>{dash(s['queue'])}</dd>"
            "<dt title='What the broker last heard from the capture "
            "service: its birth message, or its Last Will if it dropped'>"
            f"Service status</dt><dd>{avail}{note}</dd></dl>")


def capture_card(tap):
    """The scanner panel, wrapped in the element the poll replaces.

    One id now: the MQTT log used to be a page of its own and this panel
    carried a link to it, which the copy on that page had to be rendered
    without. Both logs are tabs on this page, so there is one of everything.
    """
    return f"<div class=card id=scanner>{scanner_inner(tap)}</div>"


def svclog_inner(service):
    """The service's last lines. Inner HTML only, like log_inner below.

    Only ever reached while its tab is open. It shells out to journalctl,
    which is the whole reason the panel starts closed: the index used to pay
    for this on every single load, to show forty lines nobody had asked for.
    """
    return f"<pre>{html.escape(service_log(service))}</pre>"


def log_inner(tap):
    """The message tail. Inner HTML only, for the same reason as above."""
    # Each message is a stacked block rather than a table row: a status
    # payload is 250 characters of JSON and a phone is 375 px wide, so
    # anything with columns either overflows sideways or squeezes the
    # payload into a ribbon.
    rows = []
    for e in tap.log():
        when = time.strftime("%H:%M:%S", time.localtime(e["t"]))
        flag = " <b title='retained'>R</b>" if e["retained"] else ""
        rows.append(f"<div class=ev><div class=evhead>{when} "
                    f"{html.escape(e['topic'])}{flag}</div>"
                    f"<div class=evbody>{html.escape(e['payload'])}</div></div>")
    if rows:
        return "".join(rows)
    return ("<p class=hint style='margin:0'>Nothing yet. Retained state "
            "arrives the moment the broker answers; everything else appears "
            "as it happens.</p>")


def main_page(cfg, token, message=None, error=None):
    st = state()
    out = []
    if message:
        out.append(f"<div class='card msg'>{html.escape(message)}</div>")
    if error:
        out.append(f"<div class='card err'>{html.escape(error)}</div>")
    if st["error"]:
        out.append(f"<div class='card err'>{html.escape(st['error'])}</div>")
        return page("".join(out))

    drift = ""
    if st["behind"]:
        drift = f" <span class=warn>· {st['behind']} behind origin</span>"
    elif st["ahead"]:
        drift = f" <span class=warn>· {st['ahead']} ahead of origin</span>"
    dirty = " <span class=warn>· uncommitted changes</span>" if st["dirty"] else ""

    out.append(capture_card(Handler.tap))

    hidden = f"<input type=hidden name=token value='{html.escape(token)}'>"
    options = "".join(
        f"<option value='{html.escape(b)}'"
        f"{' selected' if b == st['branch'] else ''}>{html.escape(b)}"
        f"{' · local only' if b in st.get('local_only', ()) else ''}</option>"
        for b in st["branches"])

    # Which commit is checked out, and the two things you can do about it,
    # in one card: the details were a box of their own above the controls
    # that change them, which read as status rather than as the thing you
    # were about to act on.
    out.append("<div class=card><h2>Branch Control</h2><dl>"
               f"<dt>Branch</dt><dd>{html.escape(st['branch'])}{drift}{dirty}</dd>"
               f"<dt>Commit</dt><dd>{html.escape(st['commit'])}</dd>"
               f"<dt>Updated</dt><dd>{html.escape(st['when'])}</dd>"
               f"<dt>Path</dt><dd>{html.escape(st['repo'])}</dd>"
               f"<dt>Checked</dt><dd>{checked_line(st)}</dd></dl>"
               "<div class=row style='margin-top:1rem'>"
               f"<form class=picker method=post action='/act'>{hidden}"
               "<input type=hidden name=action value=checkout>"
               f"<select name=branch>{options}</select>"
               "<button>Switch branch</button></form>"
               f"<form method=post action='/act'>{hidden}"
               "<input type=hidden name=action value=pull>"
               "<button>Update this branch</button></form>"
               "</div>"
               "<p class=hint style='margin:.75rem 0 0'>This page asks GitHub "
               "what is new each time it loads, so reload it to check again. "
               "Update this branch brings those commits down. Neither "
               "switching nor updating takes effect until the service "
               "restarts.</p></div>")

    out.append("<div class=card><h2>Service Control</h2><div class=row>")
    for action, label in (("restart", "Restart service"),
                          ("restart_web", "Restart web server")):
        out.append(f"<form method=post action='/act'>{hidden}"
                   f"<input type=hidden name=action value={action}>"
                   f"<button class=secondary>{label}</button></form>")
    out.append("</div><p class=hint style='margin:.75rem 0 0'>Restart service "
               "is what picks up a branch switch or an update. An update to "
               "this page itself needs the web server, which takes a few "
               "seconds and comes back on its own.</p></div>")

    # Both logs live behind one tab strip, and both start closed - the page
    # renders neither, so a load costs no journalctl and no message render.
    # Opening a tab starts it following along; clicking it again closes it.
    tabs = ["<button class=tab type=button data-tab=service "
            "aria-controls=svclog aria-expanded=false>Service log</button>"]
    panels = ["<div class=panel id=svclog hidden></div>"]
    if Handler.tap is not None:
        tabs.append("<button class=tab type=button data-tab=mqtt "
                    "aria-controls=log aria-expanded=false>MQTT log</button>")
        panels.append("<div class='panel log' id=log hidden></div>")
    held = Handler.tap.capacity if Handler.tap is not None else 0
    note = ("Both start closed, and a closed one costs nothing: the service "
            "log shells out to journalctl and the MQTT log renders the last "
            f"{held} messages held in memory. Open one and it keeps up on "
            "its own. <b>R</b> marks a retained MQTT message - state the "
            "broker was already holding, not something that just happened."
            if Handler.tap is not None else
            "The log starts closed, and a closed one costs nothing: it "
            "shells out to journalctl only while it is open. Open it and it "
            "keeps up on its own.")
    # The note sits inside the card, under the panels, where the other two
    # cards keep theirs - a hint floating below the box read as a caption on
    # the page rather than on the thing it explains.
    out.append(f"<div class=card><div class=tabs>{''.join(tabs)}</div>"
               f"{''.join(panels)}"
               f"<p class=hint style='margin:.75rem 0 0'>{note}</p></div>")

    # The branch, the commit and the fetch are answers to questions nobody
    # asks twice a second, so they still only change on a reload.
    return page("".join(out), live=True)


# ----------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    server_version = "BasilCaptureAdmin/1"
    cfg = {}
    # Set once in main(). None when there is no mqtt section in config.yaml,
    # or when paho isn't installed.
    tap = None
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

    def _redirect(self, location="/", cookie=None, flash=None):
        """303 after a POST, so the browser's address bar ends up on a GET.

        Without this the result page IS the POST response, and a refresh asks
        the browser to send it again - which on this page means switching a
        branch or restarting a service for a second time.
        """
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", self._session_cookie(cookie))
        if flash is not None:
            self.send_header("Set-Cookie", self._flash_cookie(flash))
        self.end_headers()

    @staticmethod
    def _session_cookie(token):
        # SameSite=Strict is the CSRF defence; the token in each POST body is
        # the belt to its braces.
        return (f"{COOKIE}={token}; HttpOnly; SameSite=Strict; "
                f"Path=/; Max-Age=86400")

    @staticmethod
    def _flash_cookie(payload):
        """The outcome to show after the redirect, or "" to clear it."""
        if not payload:
            return f"{FLASH}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
        value = quote(json.dumps(payload)[:FLASH_MAX])
        return (f"{FLASH}={value}; HttpOnly; SameSite=Strict; "
                f"Path=/; Max-Age=60")

    def _read_flash(self):
        """(message, error) left by the POST that redirected here."""
        raw = self.headers.get("Cookie")
        if not raw:
            return None, None
        try:
            data = json.loads(unquote(SimpleCookie(raw)[FLASH].value))
        except (KeyError, ValueError):
            return None, None
        if not isinstance(data, dict):
            return None, None
        return data.get("m"), data.get("e")

    def _send(self, body, code=200, cookie=None, clear_flash=False):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", self._session_cookie(cookie))
        if clear_flash:
            # Shown once: a refresh should not keep reporting a switch that
            # happened a minute ago.
            self.send_header("Set-Cookie", self._flash_cookie(None))
        self.end_headers()
        self.wfile.write(body)

    def _send_logo(self):
        path = logo_path()
        try:
            with open(path, "rb") as f:
                body = f.read()
        except (OSError, TypeError):
            self._send(page("<div class='card err'>No logo in this "
                            "checkout</div>"), 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        # It changes about never, and this saves 300 KB on every page view.
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def _send_state(self):
        """The fragments the poll swaps in, as JSON.

        The page says which it has; everything is on offer, but the index
        would otherwise be handed 200 rendered messages twice a second to
        throw away.
        """
        tap = self.tap
        query = parse_qs(self.path.partition("?")[2])
        wanted = set(query.get("ids", ["scanner"])[0].split(","))
        builders = {
            "scanner": lambda: scanner_inner(tap) if tap else None,
            "log": lambda: log_inner(tap) if tap else None,
            # Not gated on the tap: journalctl is exactly what you want to
            # read when MQTT is the thing that is broken.
            "svclog": lambda: svclog_inner(self.cfg["service"]),
        }
        body = json.dumps({
            name: build() for name, build in builders.items()
            if name in wanted
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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
        if self.path.split("?")[0] == "/logo.png":
            # No token needed: it is the same logo that is painted on the
            # front of the hardware, and the page it decorates includes the
            # login screen.
            self._send_logo()
            return
        path = self.path.split("?")[0]
        if path not in ("/", "/mqtt", "/state"):
            self._send(page("<div class=card>Not found</div>"), 404)
            return
        if not self._authorized(self._cookie_token()):
            self._send(login_page(), 401)
            return
        if path == "/state":
            self._send_state()
            return
        if path == "/mqtt":
            # It was a page of its own once. Keep the address working: an
            # old bookmark lands on the index with that tab already open.
            self.send_response(302)
            self.send_header("Location", "/?tab=mqtt")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/?restarting=1":
            # Served by the process that is seconds from exiting; by the time
            # this page reloads, its replacement is answering. The flash goes
            # now, so the page that comes back isn't still announcing it.
            self._send(restarting_page(), clear_flash=True)
            return
        # Under the same lock as the actions: one git operation at a time,
        # so a load during a pull waits for it rather than racing it.
        with self._lock:
            auto_fetch()
        message, error = self._read_flash()
        self._send(main_page(self.cfg, self._cookie_token(),
                             message=message, error=error),
                   clear_flash=bool(message or error))

    def do_POST(self):
        path = self.path.split("?")[0]
        form = self._form()
        token = form.get("token", [""])[0]

        if path == "/login":
            if not self._authorized(token):
                self._send(login_page("Wrong token."), 401)
                return
            self._redirect("/", cookie=token)
            return

        if path != "/act":
            self._send(page("<div class=card>Not found</div>"), 404)
            return

        # Both must check out: the cookie proves the session, the body token
        # proves this request came from our own page.
        if not (self._authorized(self._cookie_token())
                and self._authorized(token)):
            self._send(login_page("Session expired."), 401)
            return

        name = form.get("action", [""])[0]
        action = ACTIONS.get(name)
        if action is None:
            self._redirect("/", flash={"e": "Unknown action"})
            return

        # One git operation at a time; two overlapping checkouts would be a
        # fine way to leave the Pi somewhere nobody chose.
        with self._lock:
            try:
                message, error = action(self.cfg, form), None
            except CommandError as e:
                message, error = None, str(e)
        # The restart answers from a process that is seconds from exiting,
        # so it lands on a page that waits rather than on one that will be
        # refused mid-restart.
        target = "/?restarting=1" if name == "restart_web" and not error else "/"
        self._redirect(target, flash={"m": message, "e": error})


def load_config(path):
    with open(path) as f:
        whole = yaml.safe_load(f) or {}
    cfg = whole.get("web_admin") or {}
    token = str(cfg.get("token") or "")
    if len(token) < 8:
        sys.exit("web_admin.token must be set in config.yaml, 8+ characters. "
                 "Refusing to start without one - this page can change the "
                 "code the Pi runs.")
    # The scanner's own broker settings, reused as-is: one place to change
    # the password, and no chance of this page watching a different broker
    # from the one the Pi talks to. `web_admin.mqtt: false` opts out.
    mqtt_cfg = whole.get("mqtt") or {}
    if not mqtt_cfg.get("host") or cfg.get("mqtt") is False:
        mqtt_cfg = None
    return {
        "token": token,
        "host": cfg.get("host", "0.0.0.0"),
        "port": int(cfg.get("port", 8088)),
        "service": cfg.get("service", DEFAULT_SERVICE),
        "mqtt": mqtt_cfg,
    }


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Basil Capture web admin")
    ap.add_argument("-c", "--config", default=os.path.join(PI_DIR, "config.yaml"))
    args = ap.parse_args()

    Handler.cfg = load_config(args.config)
    if Handler.cfg["mqtt"] and MqttTap is not None:
        Handler.tap = MqttTap(Handler.cfg["mqtt"])
        Handler.tap.start()
    elif Handler.cfg["mqtt"]:
        print("paho-mqtt isn't installed, so the scanner panel is off",
              file=sys.stderr)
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
        if Handler.tap is not None:
            Handler.tap.stop()


if __name__ == "__main__":
    main()
