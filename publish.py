"""Publish the gift guide "Ost, du Fröhliche!" from its shared Nextcloud folder, once nobody has changed it for two minutes.

GitHub runs this every few minutes. The folder is read over WebDAV; nothing runs on the Nextcloud server.
Each run publishes a mirror of the folder as it is. The folder's own .moss/config.toml names Geheimtipps and its
categories as guest folders, so moss publishes a stranger's page as its name, its text and its links.
The publishing key comes from a secret and never enters the folder. What moss remembers between runs
(its record of the last publish) is written back to the folder's .moss.

usage: python3 -I publish.py live|test [--now] [--gone-on-purpose] [--dry-run]
--now skips the wait, --gone-on-purpose publishes although many of the site's own pages are gone,
--dry-run asks moss what would change and saves nothing.
Environment: NC_URL, NC_USER, NC_PASSWORD; to publish also MOSS_PUBLIC_JSON and MOSS_SECRET_KEY;
MOSS_CLI runs that moss binary instead of the pinned release.
"""
import base64, email.utils, hashlib, io, json, os, pathlib, subprocess, sys, tarfile, tempfile, time
import unicodedata, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath as P

NAME = "Ost, du Fröhliche"
which = sys.argv[1] if len(sys.argv) > 1 else ""
if which not in ("live", "test"):
    sys.exit(__doc__)
SITE, FOLDER = {"live": ("ost-du-froehliche", NAME), "test": ("ost-du-froehliche-staging", NAME + " (Test)")}[which]
STATE = f"Veröffentlichung/{SITE}"
GUESTS = "Geheimtipps"
PICTURES = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
THEME = (".moss/config.toml", ".moss/redirects.json", ".moss/templates/", ".moss/theme/")
# what moss writes and reads again next run; not part of what the folder says, so it never triggers a publish
REMEMBERED = (".moss/state.toml", ".moss/deploy/", ".moss/data/")
QUIET = 120
RETRY = 600
MOSS = [os.environ["MOSS_CLI"]] if os.environ.get("MOSS_CLI") else ["npx", "-y", "@symbiosis-lab/moss@0.15.30"]
flags = set(sys.argv[2:])

URL = os.environ["NC_URL"].rstrip("/")
AUTH = "Basic " + base64.b64encode(f"{os.environ['NC_USER']}:{os.environ['NC_PASSWORD']}".encode()).decode()
ROOT = "/remote.php/dav/files/" + urllib.parse.quote(os.environ["NC_USER"]) + "/"


def say(text):
    print(text, flush=True)


def dav(method, path, data=None, headers=None):
    """One WebDAV request below the account's files, retried while the server is unreachable or failing."""
    url = URL + ROOT + urllib.parse.quote(path)
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": AUTH, **(headers or {})})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return e.code, e.read()
            problem = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            problem = type(e).__name__
        time.sleep(15 * (attempt + 1))
    # never the address: it is a secret
    sys.exit(f"::error::Nextcloud did not answer ({problem}) for {method} {path}")


PROPFIND = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
            b'<d:getetag/><d:getlastmodified/><d:resourcetype/></d:prop></d:propfind>')


def listing():
    """{path in the folder, NFC: (path as stored, is a folder, etag, modified)}; "" is the folder itself."""
    status, body = dav("PROPFIND", FOLDER + "/", PROPFIND, {"Depth": "infinity", "Content-Type": "application/xml"})
    if status != 207:
        sys.exit(f"::error::Listing the shared folder failed: HTTP {status}")
    base = urllib.parse.urlparse(URL).path + ROOT + FOLDER + "/"
    entries = {}
    for r in ET.fromstring(body).iter("{DAV:}response"):
        stored = urllib.parse.unquote(r.findtext("{DAV:}href"))[len(urllib.parse.unquote(base)):].rstrip("/")
        prop = r.find(".//{DAV:}prop")
        entries[unicodedata.normalize("NFC", stored)] = (
            stored,
            prop.find("{DAV:}resourcetype/{DAV:}collection") is not None,
            prop.findtext("{DAV:}getetag") or "",
            email.utils.parsedate_to_datetime(prop.findtext("{DAV:}getlastmodified")).timestamp(),
        )
    return entries


def read_it(r):
    """Whether the site is built from this file, or moss remembers it."""
    if r.as_posix().startswith(THEME + REMEMBERED):
        return True
    if any(x.startswith((".", "Icon")) for x in r.parts) or "(conflicted copy" in r.name:
        return False
    kind = r.suffix.lower()
    # moss takes only pages from a guest folder
    return kind == ".md" or (kind in PICTURES and r.parts[0] != GUESTS)


def load_state():
    status, body = dav("GET", STATE + "/state.json")
    return json.loads(body) if status == 200 else {}


def save_state(state):
    for part in ("Veröffentlichung", STATE):
        dav("MKCOL", part)
    if dav("PUT", f"{STATE}/state.json", json.dumps(state).encode())[0] not in (200, 201, 204):
        sys.exit("::error::Saving state.json failed")


def remember(out, src):
    """Write back to the folder's .moss what moss changed there, so the next run's mirror starts from it."""
    now = {p.relative_to(out).as_posix(): p.read_bytes() for p in out.joinpath(".moss").rglob("*")
           if p.is_file() and p.relative_to(out).as_posix().startswith(REMEMBERED)}
    for path, data in sorted(now.items()):
        if src.get(path) == data:
            continue
        parent = P(path).parent
        for depth in range(1, len(parent.parts) + 1):
            dav("MKCOL", f"{FOLDER}/{P(*parent.parts[:depth])}")
        if dav("PUT", f"{FOLDER}/{path}", data)[0] not in (200, 201, 204):
            sys.exit(f"::error::Saving {path} failed")
    for path in sorted(set(src) - set(now)):
        if path.startswith(REMEMBERED):
            dav("DELETE", f"{FOLDER}/{path}")


def summary(text):
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text + "\n")


def hold(state, mark, why, retry=False):
    """Publish nothing. The first time for this state of the folder the run fails, so GitHub mails it;
    later runs stay quiet until the folder changes, or, with retry, try again every RETRY seconds."""
    first = state.get("held") != mark
    state.update(held=mark, why=why, held_at=time.time(), retry=retry)
    save_state(state)
    summary(f"**Not published:** {why}")
    if first:
        sys.exit(f"::error::Not published: {why}")
    say(f"Still not published: {why}")
    sys.exit(0)


entries = listing()
files = {k: v for k, v in entries.items() if k and not v[1] and read_it(P(k))}
mark = hashlib.sha256(pathlib.Path(__file__).read_bytes() + b"".join(
    k.encode() + b"\0" + v[2].encode() + b"\0" for k, v in sorted(files.items()) if not k.startswith(REMEMBERED))).hexdigest()
state = load_state()
age = time.time() - entries[""][3]
if mark == state.get("published"):
    if entries[""][3] > state.get("published_at", 0):  # changed and changed back: the site still shows the folder
        state["published_at"] = time.time()
        save_state(state)
    say("Nothing new since the last publish.")
    sys.exit(0)
if "--now" not in flags and age < QUIET:
    say(f"The folder changed {int(age)} s ago; it is published once it has been quiet for {QUIET} s.")
    sys.exit(0)
if (mark == state.get("held") and not flags & {"--now", "--gone-on-purpose"}
        and not (state.get("retry") and time.time() - state.get("held_at", 0) > RETRY)):
    say(f"Still not published, and nothing changed since: {state.get('why')}")
    sys.exit(0)

src = {}
for path, (stored, _, _, _) in files.items():
    status, data = dav("GET", f"{FOLDER}/{stored}")
    if status != 200:
        sys.exit(f"::error::Reading {path} failed: HTTP {status}")
    src[path] = data

work = pathlib.Path(tempfile.mkdtemp())
out = work / NAME
for path, data in src.items():
    (out / path).parent.mkdir(parents=True, exist_ok=True)
    (out / path).write_bytes(data)
# Until a site's first publish in place, what moss remembers is still in the private state folder.
if not any(k.startswith(REMEMBERED) for k in src):
    status, remembered = dav("GET", STATE + "/moss.tar.gz")
    if status == 200:
        with tarfile.open(fileobj=io.BytesIO(remembered)) as t:
            t.extractall(out, members=[m for m in t if m.name.startswith(tuple(r.rstrip("/") for r in REMEMBERED))],
                         filter="data")

own = [k for k in src if k.endswith(".md") and not k.startswith((GUESTS + "/", ".moss/"))]
if f"{NAME}.md" not in src:
    hold(state, mark, "the home page is missing")
if len(own) < state.get("own", 0) - 3 and "--gone-on-purpose" not in flags:
    hold(state, mark, f"{state['own'] - len(own)} of the site's own pages are gone; "
                      "if that was meant, run the workflow by hand with 'gone on purpose'")

identity = work / "identity"
identity.mkdir()
(identity / "public.json").write_text(os.environ["MOSS_PUBLIC_JSON"])
(identity / "secret-key").write_text(os.environ["MOSS_SECRET_KEY"])
(identity / "secret-key").chmod(0o600)

deploy = MOSS + ["deploy", str(out), f"--site-id={SITE}"]
# an edit undone in Nextcloud looks like an outdated copy to moss; this copy was read a moment ago
deploy += ["--dry-run"] if "--dry-run" in flags else ["--accept-stale-content"]
run = subprocess.run(deploy, capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL,
                     env={**os.environ, "MOSS_IDENTITY_DIR": str(identity)})
report = run.stdout + run.stderr
say(report)
if "--dry-run" in flags:
    sys.exit(run.returncode)
if run.returncode:
    hold(state, mark, "moss refused: " + report.strip()[-400:], retry=True)

remember(out, src)
state.update(published=mark, published_at=time.time(), own=len(own), held=None, why=None, retry=False)
save_state(state)
guests = sum(k.startswith(GUESTS + "/") for k in src)
line = next((l for l in report.splitlines() if l.startswith("Published ")), "Published.")
summary(f"{line}\n\n{len(own)} pages of the site's own, {guests} from visitors.")
say(f"{len(own)} pages of the site's own, {guests} from visitors.")
