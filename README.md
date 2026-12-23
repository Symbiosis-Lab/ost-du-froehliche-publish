# Ost, du Fröhliche! publishes itself

The gift guide [Ost, du Fröhliche!](https://ost-du-froehliche.mosspub.page) is a folder on Nextcloud. Anyone can add a tip to its `Geheimtipps` folder in the browser, without an account; the curators copy the tips they like into `Geschenke`. Every few minutes this workflow looks at the folder, and once nobody has changed it for two minutes, publishes it with [moss](https://mosspub.com).

- Nothing runs on the Nextcloud server. GitHub reads the folder over WebDAV, the way any Nextcloud app does.
- A visitor's page is published as its name, its text and its links: no HTML, no scripts, no settings of its own. The folder's own `.moss/config.toml` asks moss for that, naming `Geheimtipps` and each category in it under `[build] guest`, and `Geschenke`, where the curators copy tips, under `[build] plain`. Nothing is published while it does not name both folders.
- Nothing is published, and the run fails, when the home page or the guest folder is missing, when a public link may change the whole folder, or when more than three of the site's own pages are gone at once. Run the workflow by hand with "gone on purpose" when that was meant.
- After every run the guide's Geheimtipps page is opened; the run fails when it does not answer.
- The publishing key and the Nextcloud login are secrets of this repository. What moss remembers between runs is in the folder's `.moss/`; when the folder was last published is kept in a Nextcloud folder shared with nobody.

The same workflow publishes [Fokus Sachsen-Anhalt](https://fokus-lsa.mosspub.page) from its own Nextcloud folder. Nobody but its editors can write that folder, so all of it goes out as written, with the same moss as Grit's desktop. Her own laptop can publish the same folder at any time, so moss's stale-copy guard stays on.

For every site the run is one more computer with the folder: it copies the folder as moss reads it and writes back only the `.moss/` files moss changed (never a page), over the version it read. Each site is one row of `SITES` in `publish.py`, with its own moss release, and has its own GitHub environment holding its publishing key.

Run the workflow by hand from the Actions tab to publish at once, or to publish the test copy.
