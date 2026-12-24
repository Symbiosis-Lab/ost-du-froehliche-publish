"""Publish a moss site from its shared Nextcloud folder, once nobody has changed it for two minutes.

GitHub runs this every few minutes. The folder is read over WebDAV; nothing runs on the Nextcloud server.
Whatever a stranger wrote stays text and links wherever it is copied to; only a site's own pages go out as they are.
The publishing key comes from a secret and never enters the folder. What moss must remember between runs
(its record of the last publish, the ids it gave new pages) is kept in a Nextcloud folder shared with nobody.
A site whose folder is all its own, with no guests (fokus-lsa), is different: the run is one more computer with
the folder. It publishes an exact copy of the folder, and writes back to the folder what moss wrote in `.moss/`.
When its `.moss/config.toml` has forms with an inbox, every run, published or not, also pulls the site's new form
entries and puts each into that inbox folder; inbox pages are never published and never replace a file.

usage: python3 -I publish.py live|test|fokus-lsa|fokus-review [--now] [--gone-on-purpose] [--dry-run] [--seed]
--seed (once, whole-folder sites) puts the remembered record into the folder's `.moss/`, never overwriting;
--now skips the wait, --gone-on-purpose publishes although many of the site's own pages are gone,
--dry-run asks moss what would change and saves nothing.
Environment: NC_URL, NC_USER, NC_PASSWORD; to publish also MOSS_PUBLIC_JSON and MOSS_SECRET_KEY.
"""
import base64, datetime, email.utils, hashlib, html, io, json, os, pathlib, re, subprocess, sys, tarfile, tempfile, time
import tomllib, unicodedata, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath as P

ALL = None
OST = "Ost, du Fröhliche"
OST_ROW = dict(
    moss="0.15.32",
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
    # everyone the folder is shared with is trusted, so all of it is the site's own; a run holds on a public write link
    "fokus-lsa": dict(site="fokus-lsa", moss="0.15.35", folder="Fokus Sachsen-Anhalt", name="Fokus Sachsen-Anhalt", home="index.md",
                      ours=ALL, guests=None, guest_categories=set()),
    # the review copy: its form entries are delivered into the folder's inbox on every run
    "fokus-review": dict(site="fokus-lsa-review-21dez", moss="0.15.35", folder="Fokus Sachsen-Anhalt (Staging)",
                         name="Fokus Sachsen-Anhalt (Staging)", home="index.md", ours=ALL, guests=None, guest_categories=set(),
                         records_from_submissions=True),
}
which = sys.argv[1] if len(sys.argv) > 1 else ""
if which not in SITES:
    sys.exit(__doc__)
row = SITES[which]
SITE, FOLDER, NAME, HOME, OURS, GUESTS, GUEST_CATEGORIES = (
    row[k] for k in ("site", "folder", "name", "home", "ours", "guests", "guest_categories"))
# the whole folder is what moss reads, as on her own computer; it is not filtered and has no private memory
WHOLE = OURS is ALL and not GUESTS
STATE = f"Veröffentlichung/{SITE}"
PICTURES = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
THEME = (".moss/config.toml", ".moss/redirects.json", ".moss/templates/", ".moss/theme/")
REMEMBERED = (".moss/state.toml", ".moss/deploy", ".moss/data")
QUIET = 120
RETRY = 600
MOSS_VERSION = row["moss"]  # the release the site's editors run
MOSS = ["npx", "-y", f"@symbiosis-lab/moss@{MOSS_VERSION}"]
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


def copied(path):
    """Whether the whole-folder copy holds this file: everything moss reads on her computer."""
    return not path.startswith(LOCAL) and P(path).name != "Icon\r"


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
    written = set()
    owed = {}
    for path, data in changes.items():
        status = put_back(path, data, etags.get(path))
        if status in (200, 201, 204):
            written.add(path)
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
    return written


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
    # a whole-folder copy was read a moment ago and carries the folder's record, so moss's stale-copy guard stays on
    return args if WHOLE else args + ["--accept-stale-content"]


def fingerprint(files, guests_there, inboxes=()):
    """What the site is built from; the form inboxes are never published, so what lands in them changes nothing."""
    return hashlib.sha256(pathlib.Path(__file__).read_bytes() + bytes([guests_there]) + b"".join(
        k.encode() + b"\0" + v[2].encode() + b"\0" for k, v in sorted(files.items())
        if not k.startswith(tuple(i + "/" for i in inboxes)))).hexdigest()


def fetch(files):
    """{path: bytes} of these folder files."""
    got = {}
    for path, (stored, _, _, _) in files.items():
        status, data = dav("GET", f"{FOLDER}/{stored}")
        if status != 200:
            sys.exit(f"::error::Reading {path} failed: HTTP {status}")
        got[path] = data
    return got


def lay_out(out, contents):
    """Write {path: bytes} below `out`."""
    for path, data in contents.items():
        (out / path).parent.mkdir(parents=True, exist_ok=True)
        (out / path).write_bytes(data)


def sign_in(out):
    identity = out / ".moss/identity"
    identity.mkdir(parents=True, exist_ok=True)
    (identity / "public.json").write_text(os.environ["MOSS_PUBLIC_JSON"])
    (identity / "secret-key").write_text(os.environ["MOSS_SECRET_KEY"])
    (identity / "secret-key").chmod(0o600)


FORMS = ".moss/data/forms/"
RECEIPTS = FORMS + "delivered/"


def inbox_folders(files):
    """Where the folder's forms file their entries (`[forms.*] inbox`, and its `held` folder inside); () without forms."""
    if ".moss/config.toml" not in files:
        return ()
    config = fetch({".moss/config.toml": files[".moss/config.toml"]})[".moss/config.toml"]
    forms = tomllib.loads(config.decode()).get("forms", {})
    return tuple(sorted({d for f in forms.values() if f.get("inbox")
                         for d in (f["inbox"], f"{f['inbox']}/{f.get('held', 'Zurückgestellt')}")}))


def receive(out, inboxes, entries):
    """Pull the hosted site's new form entries into the copy and put each new inbox page into the folder, never over
    a file. A receipt per entry number outlives the page, so a moved or edited page never comes back.
    Returns what stopped it, or None."""
    run = subprocess.run(MOSS + ["data", "pull", str(out), "forms"], capture_output=True, text=True, timeout=300)
    try:
        pulled = isinstance(json.loads(run.stdout).get("forms"), int)
    except ValueError:
        pulled = False
    if run.returncode or not pulled:
        return "Pulling the form entries failed: " + (run.stderr or run.stdout).strip()[-300:]
    (out / RECEIPTS).mkdir(parents=True, exist_ok=True)
    for inbox in inboxes:
        for page in sorted((out / inbox).glob("*.md")):
            rel = page.relative_to(out).as_posix()
            if unicodedata.normalize("NFC", rel) in entries:  # it came from the folder
                continue
            if page.is_symlink():
                return f"{rel} is a link; nothing more was delivered."
            data = page.read_bytes()
            front, _ = split_front(data.decode(errors="replace"))
            entry = re.search(r"(?m)^entry: ([0-9]{1,18})$", front or "")
            if not entry:  # a form entry may be frontmatter only
                say(f"Left {rel} alone: it is not a form entry.")
                continue
            receipt = out / RECEIPTS / str(int(entry[1]))  # one receipt per number, however it is written
            if receipt.exists():
                continue
            status = dav("PUT", f"{FOLDER}/{rel}", data, {"If-None-Match": "*"})[0]
            if status not in (201, 412) or dav("GET", f"{FOLDER}/{rel}") != (200, data):
                return f"{rel} could not be written to the folder as it is; an existing file is never replaced."
            receipt.touch()
            say(f"Delivered {rel}.")


def write_records(out, before, entries, files, state, guests_there, inboxes, problem):
    """Write back what moss wrote; when delivery stopped, the pulled entries stay at the hosted site for the next run.
    Returns the folder's new fingerprint."""
    changes = {k: v for k, v in changed(before, snapshot(out)).items()
               if not (problem and k.startswith(FORMS) and not k.startswith(RECEIPTS))}
    written = write_back(changes, {k: v[2] for k, v in entries.items()}, state)
    # A concurrent edit has not been deployed. Only advance metadata we wrote ourselves.
    if written:
        latest = listing()
        files.update({k: latest[k] for k in written if k in latest})
    return fingerprint(files, guests_there, inboxes)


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


def split_front(raw):
    """(frontmatter text or None, body) of a page."""
    raw = raw.lstrip("﻿")
    top = re.match(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", raw, flags=re.S)
    return (top[1], raw[top.end():]) if top else (None, raw)


def plain(raw, title, guest):
    """A page as its name, its text and its links. A gift keeps its SETTINGS, a guest's page has none.
    Where no address is set, the only link is where the card leads."""
    front, raw = split_front(raw[:20000])
    keep = {"title": title}
    for line in front.splitlines() if front is not None and not guest else ():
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


# A stream draws only a page's body and a form entry has none: until moss draws declared fields,
# the published copy of a moved entry gets a body like the hand-written records, from these fields only.
RECORD_DIRS = ("Spenden", "Netzwerk")
RECORD_WORDS = {
    "": dict(donate="Spendeninformationen", campaign="Kampagne", projects="Projekte", need="Spenden werden benötigt für",
             holder="Kontoinhaber", bank="Kreditinstitut", purpose="Verwendungszweck", source="Quelle der Bankverbindung"),
    "en": dict(donate="Donation information", campaign="Campaign", projects="Projects", need="Donations are needed for",
               holder="Account holder", bank="Bank", purpose="Reference", source="Source of the bank details"),
    "fr": dict(donate="Informations sur les dons", campaign="Campagne", projects="Projets", need="Les dons servent à",
               holder="Titulaire du compte", bank="Banque", purpose="Motif", source="Source des coordonnées bancaires"),
    "es": dict(donate="Información sobre donaciones", campaign="Campaña", projects="Proyectos",
               need="Las donaciones se necesitan para", holder="Titular de la cuenta", bank="Banco", purpose="Concepto",
               source="Fuente de los datos bancarios"),
}


def submission_fields(raw):
    """A form entry's fields as one-line strings (moss writes each value as JSON), or None for any other page."""
    front, body = split_front(raw.decode(errors="replace"))
    if front is None or body.strip():
        return None
    fields = {}
    for line in front.splitlines():
        key, _, value = line.partition(": ")
        try:
            value = json.loads(value)
        except ValueError:
            continue
        if isinstance(value, (str, int, float)):
            fields[key] = " ".join(str(value).split())
    return fields if fields.get("organisation") else None


def web_link(value):
    return value if re.fullmatch(r"https?://[^\s<>()\"]+", value or "") else None


def record(fields, words):
    text = lambda key: inert(fields.get(key, ""))
    site, donate, where = (web_link(fields.get(k)) for k in ("quelle", "spendenlink", "bankquelle"))
    lines = [f"### [{text('organisation')}](<{site}>)" if site else f"### {text('organisation')}", text("beschreibung")]
    if donate:
        lines.append(f"[{words['donate']}](<{donate}>)")
    lines += [f"{words[label]}: {text(key)}" for key, label in (("kampagne", "campaign"), ("projekte", "projects"),
                                                                 ("bedarf", "need")) if text(key)]
    bank = [f"{label}: {text(key)}" for key, label in (("inhaber", words["holder"]), ("iban", "IBAN"), ("bic", "BIC"),
                                                        ("bank", words["bank"]), ("zweck", words["purpose"])) if text(key)]
    if bank and where:
        bank.append(f"[{words['source']}](<{where}>)")
    elif bank and text("bankquelle"):
        bank.append(f"{words['source']}: {text('bankquelle')}")
    lines.append("\\\n".join(bank))
    return "\n\n".join(line for line in lines if line)


def record_name(path, taken):
    """The path without its date prefix, which would print under the record; the hand-written ones show none."""
    named = str(P(path).with_name(re.sub(r"^\d{4}-\d{2}-\d{2}[- ]+", "", P(path).name)))
    return path if named in taken else named


def as_records(want, inboxes):
    """{path: bytes} with every moved form entry under a list folder, never in an inbox, turned into a record."""
    done = {}
    for path, raw in want.items():
        parts = P(path).parts
        language = parts[0] if len(parts) > 2 and parts[0] in RECORD_WORDS else ""
        category = parts[1 if language else 0]
        in_inbox = any(path.startswith(inbox + "/") for inbox in inboxes)
        fields = (path.endswith(".md") and category in RECORD_DIRS and not in_inbox and submission_fields(raw)) or None
        if fields is None:
            done[path] = raw
            continue
        entry = fields.get("entry", "")
        head = (f"---\ntitle: {json.dumps(fields['organisation'], ensure_ascii=False)}\n"
                f"order: {1000 + int(entry) if entry.isdigit() else 1000}\n---\n\n")
        done[record_name(path, want.keys() | done.keys())] = (head + record(fields, RECORD_WORDS[language]) + "\n").encode()
    return done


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
    if "--dry-run" in flags:
        return
    for part in ("Veröffentlichung", STATE):
        dav("MKCOL", part)
    if remembered is not None:
        for name, data in (("moss.tar.gz", remembered), ("state.json", json.dumps(state).encode())):
            status, _ = dav("PUT", f"{STATE}/{name}", data)
            if status not in (200, 201, 204):
                sys.exit(f"::error::Saving {name} failed: HTTP {status}")
    elif dav("PUT", f"{STATE}/state.json", json.dumps(state).encode())[0] not in (200, 201, 204):
        sys.exit("::error::Saving state.json failed")


def folder_owner():
    status, body = dav("PROPFIND", FOLDER + "/", b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
                       b'<d:prop><oc:owner-id/></d:prop></d:propfind>', {"Depth": "0", "Content-Type": "application/xml"})
    try:
        owner = ET.fromstring(body).find(".//{http://owncloud.org/ns}owner-id") if status == 207 else None
    except ET.ParseError:
        return None
    return owner.text if owner is not None else None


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
    # an owner sees every share, so its empty list is complete; anyone else must find the share to itself
    if not any(me in (s.get("share_with"), s.get("uid_file_owner")) for s in shares) and folder_owner() != me:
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


def check_fokus(out):
    build = subprocess.run(MOSS + ["build", "--no-plugins", "--json", str(out)],
                           capture_output=True, text=True, timeout=300)
    if build.returncode:
        sys.exit("::error::Fokus did not build. Run moss build locally for details.")
    check_lists(pathlib.Path(json.loads(build.stdout.splitlines()[-1])["output"]))


def check_lists(root):
    for language in ("", "en", "es", "fr"):
        for tab in ("", "netzwerke"):
            page = root / language / tab / "index.html"
            content = page.read_text() if page.is_file() else ""
            main = re.search(r"<main\b[^>]*>(.*?)</main>", content, re.S)
            if not main or not re.search(r"<h2\b", main[1]) or not re.search(r'<a\b[^>]*href="https?://', main[1]):
                sys.exit(f"::error::Missing or empty list: {page.relative_to(root)}")


def main():
    state = load_state()
    if WHOLE and "--dry-run" not in flags:
        pay_owed(state)
    entries = listing()
    files = {k: v for k, v in entries.items() if k and not v[1] and (copied(k) if WHOLE else read_it(P(k)))}
    guests_there = bool(GUESTS) and entries.get(GUESTS, (None, False))[1]
    if "--seed" in flags and not WHOLE:
        sys.exit("--seed is for a site whose folder is all its own")
    if "--seed" in flags:
        for path, data in seed_files(dav("GET", STATE + "/moss.tar.gz")[1]).items():
            if "--dry-run" in flags or path in entries:
                say(f"{'Would put' if path not in entries else 'Already in the folder:'} {path}")
            else:
                say(f"{path}: HTTP {put_back(path, data, None)}")
        sys.exit(0)
    inboxes = inbox_folders(files)
    mark = fingerprint(files, guests_there, inboxes)
    age = time.time() - entries[""][3]
    if mark == state.get("published"):
        if inboxes:
            if why := open_write_link():  # a guest who can write could plant a receipt and suppress an entry
                hold(state, mark, why, retry=True)
            work = pathlib.Path(tempfile.mkdtemp())
            lay_out(work, fetch({k: v for k, v in files.items() if k.startswith(".moss/")}))
            sign_in(work)
            before = snapshot(work)
            problem = receive(work, inboxes, entries)
            state["published"] = write_records(work, before, entries, files, state, guests_there, inboxes, problem)
            save_state(state)
            if problem:
                sys.exit(f"::error::{problem}")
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

    src = fetch(files)

    work = pathlib.Path(tempfile.mkdtemp())
    out = work / NAME
    uids = {}
    if WHOLE:
        want = src
    else:
        status, remembered = dav("GET", STATE + "/moss.tar.gz")
        if status == 200:
            with tarfile.open(fileobj=io.BytesIO(remembered)) as t:
                t.extractall(out, filter="data")
            uids = json.loads((out / "uids.json").read_text()) if (out / "uids.json").exists() else {}
        want = pages(src, uids)

    own = [k for k in want if k.endswith(".md") and not k.startswith(".moss/") and not (GUESTS and k.startswith(GUESTS + "/"))
           and not k.startswith(tuple(i + "/" for i in inboxes))]
    if HOME not in want:
        hold(state, mark, "the home page is missing")
    if GUESTS and not guests_there:
        hold(state, mark, "the guest folder is missing")
    if len(own) < state.get("own", 0) - 3 and "--gone-on-purpose" not in flags:
        hold(state, mark, f"{state['own'] - len(own)} of the site's own pages are gone; "
                          "if that was meant, run the workflow by hand with 'gone on purpose'")

    lay_out(out, as_records(want, inboxes) if row.get("records_from_submissions") else want)
    sign_in(out)
    subprocess.run(MOSS + ["env", "production", str(out)], check=True, stdout=subprocess.DEVNULL)

    if SITE == "fokus-lsa":
        check_fokus(out)
    before = snapshot(out)
    run = subprocess.run(deploy_args(out, "--dry-run" in flags), capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
    report = run.stdout + run.stderr
    say(report)
    if "--dry-run" in flags:
        sys.exit(run.returncode)
    if run.returncode:
        hold(state, mark, "moss refused: " + report.strip()[-400:], retry=True)

    problem = None
    if WHOLE:
        problem = receive(out, inboxes, entries) if inboxes else None
        mark = write_records(out, before, entries, files, state, guests_there, inboxes, problem)
        remembered = None
    else:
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
        remembered = buf.getvalue()
    state.update(published=mark, published_at=time.time(), own=len(own), held=None, why=None, retry=False)
    save_state(state, remembered)
    guests = sum(bool(GUESTS) and k.startswith(GUESTS + "/") and not k.endswith("/index.md") for k in want)
    line = next((l for l in report.splitlines() if l.startswith("Published ")), "Published.")
    summary(f"{line}\n\n{len(own)} pages of the site's own, {guests} from visitors.")
    say(f"{len(own)} pages of the site's own, {guests} from visitors.")
    if problem:
        sys.exit(f"::error::{problem}")


if __name__ == "__main__":
    main()
