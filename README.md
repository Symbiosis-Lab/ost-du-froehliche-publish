# Ost, du Fröhliche! publishes itself

The gift guide [Ost, du Fröhliche!](https://ost-du-froehliche.mosspub.page) is a folder on Nextcloud. Anyone can add a tip to its `Geheimtipps` folder in the browser, without an account; the curators copy the tips they like into `Geschenke`. Every few minutes this workflow looks at the folder, and once nobody has changed it for two minutes, publishes it with [moss](https://mosspub.com).

- Nothing runs on the Nextcloud server. GitHub reads the folder over WebDAV, the way any Nextcloud app does.
- A visitor's page is published as its name, its text and its links, wherever it is copied to: no HTML, no scripts, no settings of its own.
- Nothing is published, and the run fails, when the home page or the guest folder is missing, or when more than three of the site's own pages are gone at once. Run the workflow by hand with "gone on purpose" when that was meant.
- After every run the guide's Geheimtipps page is opened; the run fails when it does not answer.
- The publishing key and the Nextcloud login are secrets of this repository. What moss remembers between runs is kept in a Nextcloud folder shared with nobody.

The same workflow publishes [Fokus Sachsen-Anhalt](https://fokus-lsa.mosspub.page) from its own Nextcloud folder. Nobody but its editors can write that folder, so all of it goes out as written; a run publishes nothing while a public link may change the folder. Fokus is published as one more computer with the folder: the run copies the whole folder as moss reads it, uses the same moss as Grit's desktop (`MOSS_VERSION`), keeps moss's stale-copy guard, and writes back only the `.moss/` files moss changed (never a page), over the version it read. Her own laptop can publish the same folder at any time. Each site is one row of `SITES` in `publish.py` and has its own GitHub environment holding its publishing key.

The review copy of Fokus (`fokus-review`, from the folder "Fokus Sachsen-Anhalt (Staging)") has forms whose entries are filed in an inbox folder. On every run, even when the folder has not changed, the workflow asks moss for the site's new entries (the same key that publishes, `moss data pull`) and puts each new page into the inbox in the folder, with `If-None-Match: *`: a file that is already there is never replaced, and the run fails if it differs. A receipt per entry number in `.moss/data/forms/delivered` keeps a page that was moved or edited from coming back. Curators publish an entry by moving it out of the inbox.

Run the workflow by hand from the Actions tab to publish at once, or to publish the test copy.
