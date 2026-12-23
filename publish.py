"""Publish a moss site from its shared Nextcloud folder, once nobody has changed it for two minutes.

GitHub runs this every few minutes. The folder is read over WebDAV; nothing runs on the Nextcloud server.
The run is one more computer with the folder: it publishes a copy of the folder as it is, and writes back what moss
wrote in `.moss/`. The publishing key comes from a secret and never enters the folder.
Where visitors may write, the folder's own `.moss/config.toml` says so, and moss publishes their pages as text and
links; a run publishes nothing while the config does not say it.

usage: python3 -I publish.py live|test|fokus-lsa [--now] [--gone-on-purpose] [--dry-run]
--now skips the wait, --gone-on-purpose publishes although many of the site's own pages are gone,
--dry-run asks moss what would change and saves nothing.
Environment: NC_URL, NC_USER, NC_PASSWORD; to publish also MOSS_PUBLIC_JSON and MOSS_SECRET_KEY.
"""
import base64, datetime, email.utils, hashlib, io, json, os, pathlib, subprocess, sys, tarfile, tempfile, time
import tomllib, unicodedata, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath as P

OST = "Ost, du Fröhliche"
# visitors write in `guest`; the curators copy what they like into `plain`. Both must be named in the folder's config
OST_ROW = dict(name=OST, home=f"{OST}.md", guest="Geheimtipps", plain="Geschenke", moss="0.15.35")
SITES = {
    "live": dict(OST_ROW, site="ost-du-froehliche", folder=OST),
    "test": dict(OST_ROW, site="ost-du-froehliche-staging", folder=OST + " (Test)"),
    # moss is the release her desktop runs
    "fokus-lsa": dict(site="fokus-lsa", folder="Fokus Sachsen-Anhalt", name="Fokus Sachsen-Anhalt", home="index.md",
                      guest=None, plain=None, moss="0.15.32"),
}
which = sys.argv[1] if len(sys.argv) > 1 else ""
if which not in SITES:
    sys.exit(__doc__)
row = SITES[which]
SITE, FOLDER, NAME, HOME, GUEST, PLAIN, MOSS_VERSION = (
    row[k] for k in ("site", "folder", "name", "home", "guest", "plain", "moss"))
STATE = f"Veröffentlichung/{SITE}"
QUIET = 120
RETRY = 600
MOSS = [os.environ["MOSS_CLI"]] if os.environ.get("MOSS_CLI") else ["npx", "-y", f"@symbiosis-lab/moss@{MOSS_VERSION}"]
# what moss keeps per computer (the key comes from the secret instead), and the paths it writes that go back
LOCAL = (".moss/build.nosync/", ".moss/identity/", ".moss/keys/")
WRITTEN_BY_MOSS = (".moss/state.toml", ".moss/redirects.json", ".moss/deploy/", ".moss/data/")
RECORDS = ".moss/deploy/records/"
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


def copied(path):
    """Whether the copy holds this file: everything moss reads on a computer with the folder."""
    if path.startswith(LOCAL) or P(path).name == "Icon\r":
        return False
    # moss takes only pages from a guest folder; whatever else a visitor puts there is not even fetched
    return not GUEST or not path.startswith(GUEST + "/") or path.endswith(".md")


def written_by_moss(path):
    return path.startswith(WRITTEN_BY_MOSS) and not path.endswith(".md")


def snapshot(out):
    """{path: bytes} of what moss writes below `.moss/` in the copy."""
    found = {}
    for f in (out / ".moss").rglob("*"):
        rel = f.relative_to(out).as_posix()
        if f.is_file() and written_by_moss(rel):
            found[rel] = f.read_bytes()
    return found


def changed(before, after):
    return {k: v for k, v in sorted(after.items()) if before.get(k) != v}


def instant(record):
    return datetime.datetime.fromisoformat(json.loads(record)["published_at"].replace("Z", "+00:00"))


def etag_of(path):
    status, body = dav("PROPFIND", f"{FOLDER}/{path}", PROPFIND, {"Depth": "0", "Content-Type": "application/xml"})
    if status != 207:
        return None
    return ET.fromstring(body).findtext(".//{DAV:}getetag") or None


def put_back(path, data, etag):
    """PUT into the folder only over the version that was read (If-Match), or only where nothing is."""
    if etag is None:
        for i in range(1, len(P(path).parts)):
            dav("MKCOL", f"{FOLDER}/{P(*P(path).parts[:i])}")
    headers = {"If-Match": etag} if etag else {"If-None-Match": "*"}
    return dav("PUT", f"{FOLDER}/{path}", data, headers)[0]


def settle_record(path, ours):
    """The publish record changed in the folder meanwhile: the newer `published_at` stays, or the run fails.
    A lost record would leave the other computers refused by the stale-copy guard."""
    for _ in range(3):
        etag = etag_of(path)
        status, theirs = dav("GET", f"{FOLDER}/{path}") if etag else (404, b"")
        try:
            if status == 200 and instant(theirs) >= instant(ours):
                say(f"Kept the newer {path} that is in the folder.")
                return
        except (ValueError, KeyError, TypeError):
            sys.exit(f"::error::{path} in the folder cannot be read as a publish record; the publish record was not saved")
        if put_back(path, ours, etag if status == 200 else None) in (200, 201, 204):
            return
    sys.exit(f"::error::The publish record {path} kept changing in the folder and was not saved")


def write_back(changes, etags, state):
    """Put what moss wrote back into her folder; a file she or another computer changed meanwhile stays as it is.
    A record that could not be put is kept in the run's own memory and put by the next run: the site is already
    live, and a folder whose record is behind it would leave every computer refused by the stale-copy guard."""
    owed = {}
    for path, data in changes.items():
        status = put_back(path, data, etags.get(path))
        if status in (200, 201, 204):
            say(f"Wrote {path} back to the folder.")
        elif status == 412 and path.startswith(RECORDS):
            settle_record(path, data)
        elif status in (412, 423):
            say(f"Left {path} alone: it changed or is locked in the folder; the next run reads it.")
        elif path.startswith(RECORDS):
            owed[path] = base64.b64encode(data).decode()
        else:
            sys.exit(f"::error::Writing {path} back failed: HTTP {status}")
    if owed:
        state["owed"] = owed
        save_state(state)
        sys.exit(f"::error::The publish record could not be written back ({', '.join(owed)}); the next run writes it first")


def pay_owed(state):
    """Put the records an earlier run published but could not write back, before anything is read from the folder."""
    for path, data in sorted(state.get("owed", {}).items()):
        settle_record(path, base64.b64decode(data))
    if state.pop("owed", None):
        save_state(state)


def seed_files(remembered):
    """The `.moss/` files a remembered tarball holds that belong in the folder."""
    with tarfile.open(fileobj=io.BytesIO(remembered)) as t:
        return {m.name: t.extractfile(m).read() for m in t.getmembers() if m.isfile() and written_by_moss(m.name)}


def deploy_args(out, dry_run):
    args = MOSS + ["deploy", str(out), f"--site-id={SITE}"]
    if dry_run:
        return args + ["--dry-run"]
    # the copy was read a moment ago and carries the folder's record, so moss's stale-copy guard stays on; but a
    # visitor's edit undone in Nextcloud looks like an old copy, and no one is there to answer
    return args + ["--accept-stale-content"] if GUEST else args


def unguarded(config):
    """Why visitors' pages would go out as they were written, or None. Fails closed."""
    try:
        build = tomllib.loads(config.decode()).get("build", {})
    except ValueError as e:
        return f".moss/config.toml cannot be read ({e})"
    if GUEST not in build.get("guest", []):
        return f'.moss/config.toml does not name "{GUEST}" under [build] guest'
    if PLAIN not in build.get("plain", []):
        return f'.moss/config.toml does not name "{PLAIN}" under [build] plain'
    return None


def fingerprint(files, guests_there):
    return hashlib.sha256(pathlib.Path(__file__).read_bytes() + bytes([guests_there]) + b"".join(
        k.encode() + b"\0" + v[2].encode() + b"\0" for k, v in sorted(files.items()))).hexdigest()


def load_state():
    status, body = dav("GET", STATE + "/state.json")
    return json.loads(body) if status == 200 else {}


def save_state(state):
    if "--dry-run" in flags:
        return
    for part in ("Veröffentlichung", STATE):
        dav("MKCOL", part)
    if dav("PUT", f"{STATE}/state.json", json.dumps(state).encode())[0] not in (200, 201, 204):
        sys.exit("::error::Saving state.json failed")


def open_write_link():
    """Why the folder cannot be trusted as the site's own, or None. Fails closed: when this account cannot
    see the folder's shares (the share to itself among them), it cannot tell that no one else may write."""
    url = (URL + "/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json&reshares=true&path="
           + urllib.parse.quote("/" + FOLDER))
    try:
        req = urllib.request.Request(url, headers={"Authorization": AUTH, "OCS-APIRequest": "true"})
        with urllib.request.urlopen(req, timeout=60) as r:
            shares = json.load(r)["ocs"]["data"]
    except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, KeyError) as e:
        return f"the folder's shares could not be read ({type(e).__name__})"
    me = os.environ["NC_USER"]
    if not any(me in (s.get("share_with"), s.get("uid_file_owner")) for s in shares):
        return "this account cannot see who the folder is shared with"
    # a public link (type 3) that may do more than read
    links = [s for s in shares if s.get("share_type") == 3 and s.get("permissions", 0) & ~1]
    if links:
        return f"a public link may change the folder (share {', '.join(str(s['id']) for s in links)}); make it read-only or remove it"
    return None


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


def main():
    state = load_state()
    if "--dry-run" not in flags:
        pay_owed(state)
    entries = listing()
    files = {k: v for k, v in entries.items() if k and not v[1] and copied(k)}
    guests_there = bool(GUEST) and entries.get(GUEST, (None, False))[1]
    mark = fingerprint(files, guests_there)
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

    if (why := open_write_link()):
        hold(state, mark, why, retry=True)

    src = {}
    for path, (stored, _, _, _) in files.items():
        status, data = dav("GET", f"{FOLDER}/{stored}")
        if status != 200:
            sys.exit(f"::error::Reading {path} failed: HTTP {status}")
        src[path] = data
    # a site published before from a cleaned copy has its publish record in the private state folder: it moves here
    moved = {}
    if not any(k.startswith(RECORDS) for k in src):
        status, remembered = dav("GET", STATE + "/moss.tar.gz")
        if status == 200:
            moved = {k: v for k, v in seed_files(remembered).items() if k not in src}
        elif status != 404:
            sys.exit(f"::error::Reading the earlier publish record failed: HTTP {status}")

    work = pathlib.Path(tempfile.mkdtemp())
    out = work / NAME
    own = [k for k in src if k.endswith(".md") and not k.startswith(".moss/") and not (GUEST and k.startswith(GUEST + "/"))]
    if HOME not in src:
        hold(state, mark, "the home page is missing")
    if GUEST and not guests_there:
        hold(state, mark, "the guest folder is missing")
    if GUEST and (why := unguarded(src.get(".moss/config.toml", b""))):
        hold(state, mark, why)
    if len(own) < state.get("own", 0) - 3 and "--gone-on-purpose" not in flags:
        hold(state, mark, f"{state['own'] - len(own)} of the site's own pages are gone; "
                          "if that was meant, run the workflow by hand with 'gone on purpose'")

    for path, data in (src | moved).items():
        (out / path).parent.mkdir(parents=True, exist_ok=True)
        (out / path).write_bytes(data)
    identity = out / ".moss/identity"
    identity.mkdir(parents=True, exist_ok=True)
    (identity / "public.json").write_text(os.environ["MOSS_PUBLIC_JSON"])
    (identity / "secret-key").write_text(os.environ["MOSS_SECRET_KEY"])
    (identity / "secret-key").chmod(0o600)
    subprocess.run(MOSS + ["env", "production", str(out)], check=True, stdout=subprocess.DEVNULL)

    before = {k: v for k, v in snapshot(out).items() if k not in moved}
    run = subprocess.run(deploy_args(out, "--dry-run" in flags), capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
    report = run.stdout + run.stderr
    say(report)
    if "--dry-run" in flags:
        sys.exit(run.returncode)
    if run.returncode:
        hold(state, mark, "moss refused: " + report.strip()[-400:], retry=True)

    write_back(changed(before, snapshot(out)), {k: v[2] for k, v in entries.items()}, state)
    # what was just written is not a change to publish again
    entries = listing()
    mark = fingerprint({k: v for k, v in entries.items() if k and not v[1] and copied(k)}, guests_there)
    state.update(published=mark, published_at=time.time(), own=len(own), held=None, why=None, retry=False)
    save_state(state)
    guests = sum(bool(GUEST) and k.startswith(GUEST + "/") for k in src)
    line = next((l for l in report.splitlines() if l.startswith("Published ")), "Published.")
    summary(f"{line}\n\n{len(own)} pages of the site's own, {guests} from visitors.")
    say(f"{len(own)} pages of the site's own, {guests} from visitors.")


if __name__ == "__main__":
    main()
