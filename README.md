# Flight tracker display: update files

These are the program files that a home-made flight tracker display
(Adafruit Matrix Portal S3 with one 64x32 LED panel, running CircuitPython)
fetches to update itself.

- `version.json` lists the newest version: each file with its size and
  SHA-256 fingerprint, and a signature.
- `v<number>/` holds that version's files.
- `here.html` is a helper for the display's own web page, served over
  https: it asks a phone where it is and hands that straight back to the
  display's page on the home network. It stores and sends nothing.

A display only installs a version whose list is signed with its own key,
which is not in this repository. The files are published here so that the
displays can reach them; this is not a general-purpose project and comes
with no support.
