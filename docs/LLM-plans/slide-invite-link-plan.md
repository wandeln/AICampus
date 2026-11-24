# Plan: Einladungslink (QR) für externe Zuschauer ohne Account — Taste I

Status: UMGESETZT (ungetestet vom Anwender, nicht committet). Abweichungen: Aufgaben-Refs (@task) bekommen Gäste wie Studis (Titel, ohne eigene Punkte); Skript-Links bleiben Links (führen zum Login, gewollt). Kontext: `slide-annotations-live-share.md`, `slide-access-levels-plan.md`.

## Ziel
- Dozent drückt in der Präsentation **I** (Invite) → Popup mit QR-Code + Link. Zuschauer (Handy/Tablet, ohne AICampus-Account) öffnen ihn und landen in der Studi-Ansicht des Decks (Folgen, Whiteboard, Notizen wie Studis).
- Link ist pro Deck persistent (überlebt Schließen der Präsentation).
- Popup: dezentes Dropdown (gleiches Auge-Menü wie bei Slide-Edit) mit 3 Stufen, Default **mit Notizen**:
  - Folien mit Notizen (Stift/Whiteboard/Laser) · nur Folien · Link ungültig
- Icon-Button „neuen Link erzeugen“ (alter Link sofort ungültig).
- I auch im Shortcuts-Panel (nur Dozenten). „Notizen“ = Stift-/Whiteboard-/Laser-Notizen; Sprechernotizen (`strip_slide_notes`) bekommen Gäste NIE.

## 1. Datenmodell (nur neue Tabelle → `create_all`, keine Migration; vor Deploy trotzdem DB-Backup)
`SlideInvite`: `deck_id` (PK), `token` (unique, index; `secrets.token_urlsafe(16)`), `level` (`off|slides|notes`, Default `notes`), `created_at`, `updated_at`, `updated_by`.
- Zeile entsteht lazy beim ersten Öffnen des Popups (GET).
- Wirksam nur, wenn `level != off`, Deck nicht gelöscht. Unabhängig von `is_visible` (Dozent darf auch unveröffentlichte Decks teilen) und vom Studi-Freigabe-Level des Decks.
- Deck-Duplikat/Kurs-Export kopieren keine Einladungen.

## 2. Gast-Authentifizierung (Kern)
Gäste haben keinen User → Cookie `aicampus_invite=<token>` (HttpOnly, SameSite=Lax, Secure bei https, Path `/`, ~30 Tage). Das Token wird bei jedem Request gegen `slide_invites` geprüft → Level-Wechsel/Regenerieren wirken sofort, kein JWT nötig.
- `GET /i/{token}` (öffentlich): ungültig/off → freundliche Seite „Link nicht (mehr) gültig“ (404). Eingeloggtes Kursmitglied → Redirect zur normalen Präsentation (kein Cookie). Sonst Cookie setzen und **302 auf die kanonische `/courses/{c}/slides/{d}/present`** (Token verschwindet aus der URL/Referer; alle JS-Pfade bleiben unverändert).
- Neue Dependency `get_optional_user` + Helper `services/slide_invite_service.py::resolve_viewer(request, session, course_id, deck_id=None)` → `(user, None)` wenn eingeloggtes Kursmitglied/Admin (Vorrang, damit Dozenten nie versehentlich Gast-Ansicht bekommen), sonst `(None, invite)` bei gültigem Cookie für genau diesen Kurs/dieses Deck, sonst 401/403.
- Gast-fähig werden nur diese Endpunkte (read-only), jeweils mit `resolve_viewer`:
  - `slides_present_page` (main.py): Gast-Kontext `current_user=None`, `is_tutor=False`, `is_guest=True`, `USER_ID=0`.
  - `GET materials/{deck}` (nur das Invite-Deck, Notizen gestrippt).
  - `GET /media/{c}/{file}` (nur Dateien, deren Name im Deck-Content vorkommt).
  - `annotations`, `annotations/slide` (nur bei `level == notes`).
  - `slides-refmap`, `script-refmap` (für @fig/@eq-Nummern; Empfehlung: für Gäste ohne Kapitel-Titel, nur Labels).
  - WS `/ws/…/live` (Cookie statt `access_token`).
- Alles andere bleibt login-pflichtig → Gäste können nirgends sonst hin.

## 3. Live (WS)
- `Conn.guest: bool`, `Conn.notes: bool` (aus Invite-Level). `Room.visible_to`: Gäste sehen Ops/Laser nur wenn `c.notes`; Folgen (Presence) wie bei Studis. Gäste bleiben read-only (wie Studis).
- Obergrenze Gast-Verbindungen pro Deck (z. B. 300).
- Dozent-Endpunkte (nur Tutor/Prof/Admin):
  - `GET /api/courses/{c}/slides/{d}/invite` → `{url, level}` (legt lazy an; URL via `_public_base_url`).
  - `PUT …/invite {level}` → speichert; Gast-Verbindungen: `notes`-Flag aktualisieren + `share`-Nachricht (Stufe notes↔slides) bzw. bei `off` schließen (Code 4403).
  - `POST …/invite/regenerate` → neues Token, alle Gast-Verbindungen schließen.
- Gast-Client bei Close 4403: Overlay „Der Einladungslink wurde deaktiviert/erneuert“.

## 4. UI (Dozent)
- `slides_present.html`: Taste **I** (`keyboard: {73: …}`, nur `HAS_NOTES`; I ist weder bei Reveal noch beim Chalkboard belegt); Shortcuts-Panel-Eintrag `data-key="73"` „Einladungslink (QR)“ (nur Tutoren).
- Popup (Stil wie Live-Popup `aicampusLive…`): großer QR (`vendor/qrcode.min.js`, lazy; weißer Rand, groß genug zum Scannen vom Beamer), darunter Link + Kopieren-Button, Dropdown (dezent, oben rechts im Popup) und Regenerieren-Icon (mit kurzer Inline-Bestätigung „Alter Link wird ungültig“). Bei `off`: QR ausgegraut/ausgeblendet. Schließen: I, Esc, Klick daneben.
- `deck-access-menu.js` generalisieren: gleiche Icons (Auge-durch / Auge / Auge+Stift), andere Texte/Endpunkt (`data-menu="invite"`), optional ohne Seiten-Reload (Event `change`).

## 5. UI (Gast)
- Präsentationsseite = Studi-Ansicht; ausgeblendet: „← Alle Folien“, Edit, PDF, Account-Menü, Benachrichtigungs-SSE (`aicampusStream` für Gäste nicht öffnen), Taste Q.
- `base.html` muss ohne `current_user` rendern (Login-Seite tut das bereits; prüfen: Push/DM/SSE-Skripte guarden).
- Bekannte v1-Grenzen: kein Live-Reload bei Inhalts-Änderungen des Decks (SSE ist login-pflichtig); Task-Querverweise führen zum Login; ein Gast-Cookie pro Browser (zweiter Link überschreibt den ersten).

## 6. Sicherheit
128-Bit-Token, Revoke/Regenerate sofort, Level `off` = kein Zugriff, Gäste read-only, nur ein Deck, Medien auf Deck-Content beschränkt, `Referrer-Policy: no-referrer` auf `/i/…`, `X-Robots-Tag: noindex`, Rate-Limit auf `/i/{token}`.

## Entscheidungen (vom Anwender bestätigt)
1. Refmap für Gäste ohne Kapitel-Titel/Sections (`chapters`), aber MIT `labels` → Nummern („Kap. 3“, „Abb. 17“) bleiben. Skript-Links der Xrefs führen Gäste zum Login (gewollt, motiviert zur Plattform).
2. Zuschauerzahl im Popup („N Zuschauer“): Anzahl verbundener Gast-WS-Verbindungen je Deck; Server schickt `{"type":"guests","n":N}` an Dozenten bei Join/Leave (und beim Verbinden eines Dozenten). Zählt Verbindungen, nicht Personen (2 Tabs = 2).
3. Cookie 30 Tage; wird bei jedem Aufruf von `/i/{token}` neu gesetzt (Laufzeit verlängert sich).

## Tests (Anwender)
I → Popup/QR; Link im Inkognito-Fenster/Handy öffnen; Stufenwechsel live (Notizen erscheinen/verschwinden, off → Overlay); Regenerieren → alter Link tot; Präsentation schließen/neu öffnen → gleicher Link; Bilder/Applets/Formeln beim Gast; Gast kann keine anderen Seiten/Decks öffnen.

## Nachtrag: Studis über Einladungslink
Eingeloggte Kursmitglieder werden von `/i/{token}` auf `…/present?invited=1` geleitet (kein Gast-Cookie, bleiben eingeloggt → Fragen/Notizen). Client hängt `?invited=1` an den WS → `Conn.viewer` (Gast oder eingeladener Nicht-Tutor) zählt in der Zuschauerzahl; Viewer-Option `autoFollow` (Gäste + eingeladene Studis) folgt beim Öffnen automatisch. Gast-Obergrenze (MAX_GUESTS) zählt weiterhin nur echte Gäste.
