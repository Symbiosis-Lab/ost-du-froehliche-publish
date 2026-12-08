# Ost, du Fröhliche! publishes itself

The gift guide [Ost, du Fröhliche!](https://ost-du-froehliche.mosspub.page) is a folder on Nextcloud. Anyone can add a tip to its `Geheimtipps` folder in the browser, without an account; the curators copy the tips they like into `Geschenke`. Every few minutes this workflow looks at the folder, and once nobody has changed it for two minutes, publishes it with [moss](https://mosspub.com).

- Nothing runs on the Nextcloud server. GitHub reads the folder over WebDAV, the way any Nextcloud app does.
- A visitor's page is published as its name, its text and its links, wherever it is copied to: no HTML, no scripts, no settings of its own. The folder's own `.moss/config.toml` says so, by naming `Geheimtipps` and each of its categories under `[build] guest`; a tip in a category not named there is not published.
- Nothing is published, and the run fails, when the home page or a folder named in `.moss/config.toml` is missing, or when more than three of the site's own pages are gone at once. Run the workflow by hand with "gone on purpose" when that was meant.
- After every run the guide's Geheimtipps page is opened; the run fails when it does not answer.
- The publishing key and the Nextcloud login are secrets of this repository; the key never enters the folder. What moss remembers between runs is written back to the folder's `.moss`.

Run the workflow by hand from the Actions tab to publish at once, or to publish the test copy.

`python3 -I test_publish.py` runs the publisher against a Nextcloud kept in memory.
