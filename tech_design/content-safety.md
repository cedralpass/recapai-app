# Content Safety — Tech Design

## Build Status

| Phase | Scope | Pull requests | Status |
|---|---|---|---|
| 1 | Urgent fixes: pop-up messages, link checks, download limits | 1 | Planned |
| 2a | Forgery protection on every form, and a Delete button | 1 | Planned |
| 2b | Browser protection headers | 1 | Planned |
| 3 | Digest and AI safety | 1, plus an iOS build | Planned |
| — | Dangerous-site warnings, reading PDFs | — | Deferred, see [below](#deferred) |

Facts were checked against `main` at `d59c25a` on 2026-12-29.

---

## Goal

People can save any page on the web, and nothing in that page or its link can harm them, other users
or the server. Saving ordinary articles works exactly as it does today.

## What already works

- Recap stores the page's **plain text**, never its HTML or scripts (`extract_article_text`).
- Templates escape titles, summaries and categories. The digest template does too.
- Page fetches only reach public addresses, including after redirects (`aiapi/safe_fetch.py`).
- Saved links must be `https`.

## Problem

| # | Gap | Effect | Phase |
|---|---|---|---|
| 1 | `base.html` shows messages with `\| safe`, and `classify_url` puts the article's link in one | A crafted link runs code in the page of the person who saved it. Happens when they reclassify an article whose site is down or blocking us. Confirmed locally | 1 |
| 2 | `fetch_public()` has no limit on size, type or total time | A huge file can use up the server's 512 MB. A 60 MB "video" downloaded in full in a local test | 1 |
| 3 | Most POST forms have no forgery token, and some GET addresses change data or start paid AI work | Another site can make a logged-in browser act, such as deleting an article at `GET /<id>/delete` | 2a |
| 4 | No protection headers | One escaping mistake is enough to run code, as in #1 | 2b |
| 5 | Digest HTML is shown with `\| safe` | Safe only while the template escapes everything | 3 |
| 6 | Page text goes to the AI with no marking, and answers are saved without limits | A page can steer its own summary or category. A title over 255 characters makes the save fail, so the article stays unclassified | 3 |

## Decisions

Made by Geoffrey on 2026-12-29:

1. **Scope:** urgent fixes, browser protections, and digest and AI safety.
2. **Links Recap can't read** (too large, or not a web page): save them, guess from the link, and say why.
3. **Dangerous-site warnings:** not now. Browsers already warn about listed sites.
4. **Deleting on the website:** add a proper button and retire the old address.

---

## Phase 1 — Urgent fixes

### Messages

- `recap/templates/base.html`: drop `| safe`, so every message is escaped.
- `recap/routes.py` `reclassify`: this is the only message that contains HTML on purpose. Its link opens
  raw job JSON, so remove the link and keep the sentence.

### Link checks

The web form and the API each have their own copy of the rules. Replace both with one function in a new
`recap/links.py`, used by `ArticleForm` and `create_article`:

- `https` only, with a hostname (as today)
- no `<`, `>`, `"`, `\`, spaces or control characters

Browsers encode these characters when a link is copied from the address bar, so real links aren't
affected. Existing articles are left alone, because escaping already makes them safe to show.

### Download limits

In `fetch_public()`, stream the response instead of reading it whole:

| Limit | Value | Why |
|---|---|---|
| Size, after unpacking | 5 MB | Same as the API's limit for page HTML |
| Total time, all redirects | 30 s | Today's 18 s timeout restarts with every chunk, so a slow site can hold a worker |
| Type | `text/html`, `application/xhtml+xml`, `text/plain`, or none given | Everything else is a file |

- Check the status code before the type, so a 403 is still reported as "blocked".
- Count bytes **after** unpacking, because a small compressed file can expand enormously. Ask only for
  `gzip` or uncompressed pages, and refuse any other encoding. One 64 KB chunk of gzip can still
  briefly expand to about 66 MB, so test memory use, not only the final size.
- Raise `UnreadablePageError` with a reason, `too_large` or `not_a_page`. A timeout counts as site down.
- Set Flask's `MAX_CONTENT_LENGTH` to 5 MB on Recap. Today's check trusts the `Content-Length` header,
  which a caller can leave out.

### Telling the user why

"Down" and "blocked" already have this path, so add a third kind, `unreadable`:

- `recap/aiapi_helper.py`: an `UNREADABLE` result beside `SITE_BLOCKED`. Send `skip_fetch`, so the AI
  service doesn't try the same link again.
- `recap/models.py`: `URL_ONLY_FILE_PREFIX`, handled in `url_only_reason`, `url_only_clause` and
  `url_guess_summary`.
- `recap/tasks.py`: store `too_large` or `not_a_page` in `fetch_status`. The column already fits them,
  so there is no migration.
- `_url_only_notice.html`: "Summary not available — this link is a file or too large for Recap to read."
- `reclassify_articles.html`: add a label. It currently shows anything that isn't "blocked" as
  "Site unreachable".

An article that already has a real summary keeps it, as with a site that is down. The iPhone app needs
no change: the API already reports `summary_available: false` for these articles.

### Tests

- A message containing HTML is shown as text, including one that arrives through Redis from a worker.
- The form and the API refuse the same bad links and accept the same good ones.
- Oversized, endless, slow and highly compressed responses stop early. Videos and PDFs are never read.
- A 403 with any content type is still "blocked".
- Old and new fetchers give the same result on a set of real article links.

---

## Phase 2a — Forgery protection and Delete

- Turn on Flask-WTF's `CSRFProtect` for the whole app. **Exempt the `api_v1` blueprint**, which uses
  bearer tokens. Without the exemption, the Chrome extension and iPhone app stop working.
- Add the token to every POST form that lacks one: mark as read (three places), clean workers, API
  token, organise, split and reclassify.
- Send it as an `X-CSRFToken` header from the scripts that POST: `index.html`, `digest.html` and
  `digest_runs.html`.
- Set `WTF_CSRF_TIME_LIMIT = None`, so a tab left open for over an hour still works. The token then
  lasts as long as the login session.
- Set the session cookie to `SameSite=Lax`, and to `Secure` in production through a setting, because
  local development uses `http`.

### Delete button

- Article page: a "Delete" button beside "Mark as read", with a confirmation.
- `POST /articles/<id>/delete` replaces `GET /<id>/delete`. Someone else's article returns 404. Today
  the lookup raises an error for one.

### GET addresses that do work

| Address | Change |
|---|---|
| `/<id>/reclassify` | POST only |
| `/organize_taxonomy`, `/user/<name>/suggest_splits` | POST starts the job, then redirects to a waiting page. Links in `user.html` and "Try again" become forms |
| `/health/workers?clean=true` | Remove `clean`. The POST version already exists |
| `/job` | Remove. It is a leftover example |
| `/articles/<id>/read` | Leave. It only marks an article as read, and it is an ordinary link |

Putting the waiting page at its own address also means that refreshing it no longer starts a second
paid job.

### Tests

The test setup turns forgery protection off, so add a client with it **on**. Check that every POST
address refuses a missing token, that every page's form succeeds, and that the API works without one.

---

## Phase 2b — Browser protection headers

| Header | Value |
|---|---|
| `Content-Security-Policy` | `default-src 'self'; script-src 'self' 'nonce-…'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'` |
| `X-Content-Type-Options` | `nosniff` |
| `Referrer-Policy` | `strict-origin-when-cross-origin` |
| `Strict-Transport-Security` | Production only |

- Create a random nonce for each request and add it to the 11 inline `<script>` blocks.
- A nonce doesn't cover inline handlers such as `onclick`. Move those in the nine templates that have
  them into scripts, using `addEventListener`.
- Inline styles stay allowed, because the digest relies on them.
- "Read full article" is a link that redirects to another site, not a form, so `form-action` doesn't
  affect it.

**Rollout:** send the policy as `Content-Security-Policy-Report-Only` first. Use every page and check
the browser console, then switch it to enforcing in a second small change.

**Tests:** every page sends the headers, no template contains an inline handler, and every `<script>`
has a nonce. The last two stop the problem from coming back.

---

## Phase 3 — Digest and AI safety

### Digest HTML

- Add `nh3`, an HTML sanitizer, to `requirements.txt`.
- Clean the digest **when it is shown**, on both web pages and in `GET /api/v1/digest/latest`, not when
  it is stored. This also covers digests already in the database, with no migration. The email is
  still sent exactly as the template makes it.
- Allow only the tags, classes and inline styles the template uses, and only `https` links. Local
  development also needs its `http://localhost` links.
- **Watch the layout:** cleaning removes the template's `<style>` block, which holds its phone layout.
  Move those rules into the app's CSS and the iPhone app's injected CSS. Compare before and after at
  phone and desktop widths.
- iPhone app: set `allowsContentJavaScript = false` in `DigestWebView.swift`. The app's own height
  measurement should still run, but confirm that in the simulator.

### Page text and AI answers

- Put page text between clear markers in the classify prompt, and tell the model that everything inside
  is content to describe, never instructions. Do the same for titles and summaries in the digest
  prompts, which are made from page text.
- Check answers before saving them, in `save_classification_result`:

| Field | Limit |
|---|---|
| Title, author | 255 characters (column size) |
| Category | 140 characters (column size), one line |
| Summary | 2,000 characters |
| Topics, sub-categories | 10 each, 100 characters each |

- Shorten long values instead of failing. Treat a missing or wrongly typed field as "Unknown".

This lowers the risk of a page steering its own summary, but can't remove it. The AI has no tools and
can't act, so the worst case stays a misleading summary, category or digest.

### Tests

- Scripts, event handlers and `javascript:` links are removed. A real digest looks the same.
- Oversized and malformed AI answers still save a usable article.
- **Paid, ask first:** classify a few normal pages and a few with hidden instructions, before and after
  the prompt change. Normal results must not get worse.

---

## Order and rollout

1 → 2a → 2b → 3. Phase 1 fixes a live bug, so it goes first. Phase 3 depends on nothing in Phase 2 and
can move earlier.

Each merge to `main` deploys, so merge one at a time and check after each:

- **Phase 1:** save an article, then save a link to a PDF and read the note.
- **Phase 2a:** log in, mark as read, delete, organise categories, generate a digest. Save from the
  Chrome extension and the iPhone app.
- **Phase 2b:** open every page and look for errors in the browser console.
- **Phase 3:** open the digest on the website and the iPhone, and check the next digest email.

Every phase can be undone by reverting its pull request. None changes the database.

## Deferred

- **Dangerous-site warnings.** If this comes back, prefer saving with a warning over blocking, because
  lists contain mistakes. First check the service's terms and what it learns about users' links.
- **Reading PDFs.** Needs its own package, and PDF readers are a common source of security bugs.
- **Virus scanning.** Not useful while Recap stores only plain text. Reconsider if it ever stores files.

## Open questions

The plan uses the default unless Geoffrey says otherwise.

1. **Is 5 MB enough for a page?** Default: yes. `docs/ios_share_extension.md` and the API already work
   within it.
2. **Should deleting be undoable?** Default: no, permanent after a confirmation, as in the iPhone app.
3. **Should an article list row have a Delete button too?** Default: no, only the article page.
4. **Is it fine to remove the `/job` example page?** Default: yes. No page links to it.
