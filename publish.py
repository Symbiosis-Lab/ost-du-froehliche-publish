"""Publish a moss site from its shared Nextcloud folder, once nobody has changed it for two minutes.

GitHub runs this every few minutes. The folder is read over WebDAV; nothing runs on the Nextcloud server.
Whatever a stranger wrote stays text and links wherever it is copied to; only a site's own pages go out as they are.
The publishing key comes from a secret and never enters the folder. What moss must remember between runs
(its record of the last publish, the ids it gave new pages) is kept in a Nextcloud folder shared with nobody.

usage: python3 -I publish.py live|test|fokus-lsa [--now] [--gone-on-purpose] [--dry-run]
--now skips the wait, --gone-on-purpose publishes although many of the site's own pages are gone,
--dry-run asks moss what would change and saves nothing.
Environment: NC_URL, NC_USER, NC_PASSWORD; to publish also MOSS_PUBLIC_JSON and MOSS_SECRET_KEY.
"""
import base64, email.utils, hashlib, html, io, json, os, pathlib, re, subprocess, sys, tarfile, tempfile, time
import unicodedata, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath as P

ALL = None
OST = "Ost, du Fröhliche"
OST_ROW = dict(
    name=OST, home=f"{OST}.md",
    # pages that go out as they are; every other page is a stranger's
    ours={f"{OST}.md", "Ideen & Links eintragen.md", "footer.md"},
    # where anyone with the link may add a page, and the sections they may add it to
    guests="Geheimtipps",
    guest_categories={
        "Bücher & Gedanken", "Merch, Spiele & Haltung", "Musik & gute Laune",
        "Selbermachen & kreativ werden", "Spenden statt Geschenke",
        "Von hier – lokal & regional", "Zeit & Erlebnisse", "Nicht sicher",
    },
)
SITES = {
    "live": dict(OST_ROW, site="ost-du-froehliche", folder=OST),
    "test": dict(OST_ROW, site="ost-du-froehliche-staging", folder=OST + " (Test)"),
    # only Grit and we can write this folder, so all of it is the site's own; a run holds if a write link appears
    "fokus-lsa": dict(site="fokus-lsa", folder="Fokus Sachsen-Anhalt", name="Fokus Sachsen-Anhalt", home="index.md",
                      ours=ALL, guests=None, guest_categories=set()),
}
which = sys.argv[1] if len(sys.argv) > 1 else ""
if which not in SITES:
    sys.exit(__doc__)
row = SITES[which]
SITE, FOLDER, NAME, HOME, OURS, GUESTS, GUEST_CATEGORIES = (
    row[k] for k in ("site", "folder", "name", "home", "ours", "guests", "guest_categories"))
STATE = f"Veröffentlichung/{SITE}"
PICTURES = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
THEME = (".moss/config.toml", ".moss/redirects.json", ".moss/templates/", ".moss/theme/")
REMEMBERED = (".moss/state.toml", ".moss/deploy", ".moss/data")
QUIET = 120
RETRY = 600
MOSS = ["npx", "-y", "@symbiosis-lab/moss@0.15.32"]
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
    """Whether the site is built from this file."""
    if r.as_posix().startswith(THEME):
        return True
    if any(x.startswith((".", "Icon")) for x in r.parts) or "(conflicted copy" in r.name:
        return False
    kind = r.suffix.lower()
    if GUESTS and r.parts[0] == GUESTS:
        known_section = len(r.parts) == 2 or (len(r.parts) == 3 and r.parts[1] in GUEST_CATEGORIES)
        return known_section and kind == ".md" and r.stem.strip().casefold() != "index"
    return kind == ".md" or kind in PICTURES


LINK = re.compile(r"<(?P<auto>https?://[^\s<>]+)>"
                  r"|\[(?P<text>[^\[\]\n]*)\]\(<?(?P<url>https?://[^\s()<>]+)>?[^()\n]*\)"
                  r"|(?P<bare>https?://[^\s<>()\[\]]+)")
# what a gift may set for itself, each only in this form
SETTINGS = {"title": r".{1,200}", "cover": r"[\w .-]+\.(svg|png|jpe?g|webp)", "external_url": r"https?://[^\s\"<>]+",
            "weight": r"-?\d{1,4}", "uid": r"[0-9a-f]{8}"}


def inert(text):
    """Text that can be neither HTML nor a moss block, a wikilink or a picture."""
    text = html.escape(html.unescape(text), quote=False)
    for c in "{}[]|":
        text = text.replace(c, f"&#{ord(c)};")
    return text.replace(":::", "&#58;&#58;&#58;").replace("!&#91;", "&#33;&#91;")


def plain(raw, title, guest):
    """A page as its name, its text and its links. A gift keeps its SETTINGS, a guest's page has none.
    Where no address is set, the only link is where the card leads."""
    raw = raw[:20000].lstrip("﻿")
    top = re.match(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", raw, flags=re.S)
    raw = raw[top.end():] if top else raw
    keep = {"title": title}
    for line in top[1].splitlines() if top and not guest else ():
        k, _, v = line.partition(":")
        v = v.strip()
        if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1].replace('\\"', '"')
        if k in SETTINGS and re.fullmatch(SETTINGS[k], v):
            keep[k] = v
    links = list(LINK.finditer(raw))
    address = lambda m: (m["auto"] or m["url"] or m["bare"]).replace('"', "%22")
    only = links[0] if len(links) == 1 and "external_url" not in keep else None
    body, at = "", 0
    for m in links:
        words = (m["text"] or "").strip()
        body += inert(raw[at:m.start()])
        if m is not only or (words and words != address(m)):
            body += f"[{inert(words or address(m))}](<{address(m)}>)"
        at = m.end()
    body += inert(raw[at:])
    # a line of --- or === would turn the line above it into a heading
    body = re.sub(r"(?m)^\s*([-=]{2,})\s*$", "", body).strip()
    if only:
        keep["external_url"] = address(only)
    head = "\n".join(f"{k}: {v if k == 'weight' else json.dumps(v, ensure_ascii=False)}" for k, v in keep.items())
    return f"---\n{head}\n---\n\n{body}\n"


def pages(files, uids):
    """What the publishing folder holds, {path: bytes}, from the shared folder's files {path: bytes}."""
    want, names = {}, set()
    guest_sections = {P(GUESTS)} if GUESTS else set()
    for path, data in sorted(files.items()):
        r = P(path)
        kind, guest = r.suffix.lower(), bool(GUESTS) and r.parts[0] == GUESTS
        if path.startswith(THEME):
            want[path] = data
            continue
        # a drawing can hold code too
        if kind == ".svg" and re.search(rb"(?i)<script|<foreignobject|javascript:|\son\w+\s*=|<!entity", data):
            say(f"Left out {path}: a drawing with code in it")
            continue
        if kind == ".md" and OURS is not ALL and path not in OURS:
            title = r.stem.strip() or "Geheimtipp"
            data = plain(data.decode("utf-8", "replace"), title, guest)
            if guest:
                section = r.parent
                slug = base = re.sub(r"\W+", " ", title.casefold()).strip()
                n = 1
                while (section, slug) in names:
                    n += 1
                    slug = f"{base} {n}"
                names.add((section, slug))
                r = section / (re.sub(r"[^\w ,.&–-]", " ", title).strip(" .") + (f" {n}" if n > 1 else "") + ".md")
                guest_sections.add(section)
            data = data.encode()
        want[r.as_posix()] = data
    # Keep the guest folder's page when it is empty; list a category only when it holds a tip.
    # search_engines on the guest folder's page covers everything in it; on a category it would hide it from that page.
    for section in guest_sections:
        extra = "search_engines: false\nchildren_depth: all\n" if section == P(GUESTS) else ""
        want[(section / "index.md").as_posix()] = f"---\ntitle: {section.name}\nnav: false\n{extra}---\n".encode()
    # each page keeps the id moss gave it when it was first published, so its address history holds
    for path, data in want.items():
        if path in uids and data.startswith(b"---\n") and b"\nuid:" not in data.split(b"\n---", 1)[0]:
            end = data.index(b"\n---", 3) + 1  # where moss itself writes it
            want[path] = data[:end] + f"uid: {uids[path]}\n".encode() + data[end:]
    return want


def load_state():
    status, body = dav("GET", STATE + "/state.json")
    return json.loads(body) if status == 200 else {}


def save_state(state, remembered=None):
    for part in ("Veröffentlichung", STATE):
        dav("MKCOL", part)
    if remembered is not None:
        for name, data in (("moss.tar.gz", remembered), ("state.json", json.dumps(state).encode())):
            status, _ = dav("PUT", f"{STATE}/{name}", data)
            if status not in (200, 201, 204):
                sys.exit(f"::error::Saving {name} failed: HTTP {status}")
    elif dav("PUT", f"{STATE}/state.json", json.dumps(state).encode())[0] not in (200, 201, 204):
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


entries = listing()
files = {k: v for k, v in entries.items() if k and not v[1] and read_it(P(k))}
guests_there = bool(GUESTS) and entries.get(GUESTS, (None, False))[1]
mark = hashlib.sha256(pathlib.Path(__file__).read_bytes() + bytes([guests_there]) + b"".join(
    k.encode() + b"\0" + v[2].encode() + b"\0" for k, v in sorted(files.items()))).hexdigest()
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

if OURS is ALL and (why := open_write_link()):
    hold(state, mark, why, retry=True)

src = {}
for path, (stored, _, _, _) in files.items():
    status, data = dav("GET", f"{FOLDER}/{stored}")
    if status != 200:
        sys.exit(f"::error::Reading {path} failed: HTTP {status}")
    src[path] = data

work = pathlib.Path(tempfile.mkdtemp())
out = work / NAME
status, remembered = dav("GET", STATE + "/moss.tar.gz")
uids = {}
if status == 200:
    with tarfile.open(fileobj=io.BytesIO(remembered)) as t:
        t.extractall(out, filter="data")
    uids = json.loads((out / "uids.json").read_text()) if (out / "uids.json").exists() else {}
want = pages(src, uids)

own = [k for k in want if k.endswith(".md") and not k.startswith(".moss/") and not (GUESTS and k.startswith(GUESTS + "/"))]
if HOME not in want:
    hold(state, mark, "the home page is missing")
if GUESTS and not guests_there:
    hold(state, mark, "the guest folder is missing")
if len(own) < state.get("own", 0) - 3 and "--gone-on-purpose" not in flags:
    hold(state, mark, f"{state['own'] - len(own)} of the site's own pages are gone; "
                      "if that was meant, run the workflow by hand with 'gone on purpose'")

for path, data in want.items():
    (out / path).parent.mkdir(parents=True, exist_ok=True)
    (out / path).write_bytes(data)
identity = out / ".moss/identity"
identity.mkdir(parents=True, exist_ok=True)
(identity / "public.json").write_text(os.environ["MOSS_PUBLIC_JSON"])
(identity / "secret-key").write_text(os.environ["MOSS_SECRET_KEY"])
(identity / "secret-key").chmod(0o600)
subprocess.run(MOSS + ["env", "production", str(out)], check=True, stdout=subprocess.DEVNULL)

deploy = MOSS + ["deploy", str(out), f"--site-id={SITE}"]
# an edit undone in Nextcloud looks like an outdated copy to moss; this copy was read a moment ago
deploy += ["--dry-run"] if "--dry-run" in flags else ["--accept-stale-content"]
run = subprocess.run(deploy, capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
report = run.stdout + run.stderr
say(report)
if "--dry-run" in flags:
    sys.exit(run.returncode)
if run.returncode:
    hold(state, mark, "moss refused: " + report.strip()[-400:], retry=True)

# moss writes an id into each page it publishes for the first time; keep them for the next run's fresh copy
for path in want:
    if path.endswith(".md") and not path.startswith(".moss/"):
        text = (out / path).read_text(errors="replace")
        found = re.search(r'(?m)^uid:\s*"?([0-9a-f]+)"?\s*$', text.split("\n---", 1)[0] if text.startswith("---") else "")
        if found:
            uids[path] = found[1]
(out / "uids.json").write_text(json.dumps(uids, ensure_ascii=False, indent=0))
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as t:
    t.add(out / "uids.json", "uids.json")
    for part in REMEMBERED:
        if (out / part).exists():
            t.add(out / part, part)
state.update(published=mark, published_at=time.time(), own=len(own), held=None, why=None, retry=False)
save_state(state, buf.getvalue())
guests = sum(bool(GUESTS) and k.startswith(GUESTS + "/") and not k.endswith("/index.md") for k in want)
line = next((l for l in report.splitlines() if l.startswith("Published ")), "Published.")
summary(f"{line}\n\n{len(own)} pages of the site's own, {guests} from visitors.")
say(f"{len(own)} pages of the site's own, {guests} from visitors.")
