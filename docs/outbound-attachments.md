# Assistant-to-user attachments

To deliver a generated local file in WebUI, the assistant writes it beneath
`artifacts/` in the **current session's selected workspace**, then emits a
standalone native media token in its reply, for example:

```text
Here are the results.
MEDIA:artifacts/chart.png
MEDIA:artifacts/report.txt
```

Use simple filenames without whitespace. Absolute paths are accepted only when
lexically inside that same session workspace's `artifacts/` directory. A relative
Markdown filesystem link is not an attachment. Neither the server's working
directory nor another profile's default workspace is used for resolution.

At turn settlement, WebUI registers eligible assistant exports on the display
message and freezes their bytes in the existing native media snapshot store.
PNG/JPEG/GIF/WebP display an inline image with an open action. All attachments
have a download action, filename, MIME type and byte size. Text, PDF, SVG, HTML
and unknown formats download rather than execute in the application origin;
SVG/HTML/unknown formats use `application/octet-stream`. A generated file must
be a single-link regular file, at most 50 MiB, and reachable without following
symlinks. Hidden files, traversal, protected runtime filenames/directories,
key files and non-export paths are refused. Do not export secrets or private
runtime data. Safe no-follow reads must be available; unsupported platforms
fail closed rather than silently weaken this boundary.

Delivery uses `/api/attachment` with the session id and an opaque registration
id. Authentication and the existing request-profile/session visibility checks
apply before serving; an id from another session/profile does not authorize
access. The existing server-owned snapshot sidecar also binds the exact export
metadata to its session/profile; imported or edited chat fields cannot mint or
reassign grants. Bindings are written atomically, read no-follow with a bounded
size, and evicted with their native snapshot. Missing bindings fail closed;
there is no implicit trust/backfill from imported message metadata. There is no
directory listing or request-selected filesystem path.
Responses use `nosniff`, sandbox CSP, safe Content-Disposition, and private
no-store caching. Registration ids are not unauthenticated bearer capabilities.

The registration belongs to the saved display message, not model context.
Saved history/reopened sessions retain the original file even if the workspace
file changes or is removed. The existing snapshot quota/retention policy still
applies; an evicted attachment returns 404, never different live bytes. Deleting
a message/session removes its delivery grant, while shared blobs remain subject
to the native snapshot quota. Public share/export behavior is unchanged; this
feature is an authenticated chat delivery path, not a public attachment link.

## Verification

Public-safe browser evidence uses generated, nonsecret fixtures (not customer
screenshots). The baseline and new UI render the same saved test conversation:

- [Before: missing relative-path deliveries](evidence/outbound-attachments-before-desktop.png)
- [After: image and typed download cards](evidence/outbound-attachments-after-desktop.png)
- [After: narrow mobile layout](evidence/outbound-attachments-after-mobile.png)

The native DOM regression can run with `HERMES_WEBUI_TEST_CHROME` pointing to an
installed Chromium executable; it uses a disposable browser profile and no live
state. It verifies root-level template/DocumentFragment replacements as well as
refusal labels. It skips explicitly if no test browser is available.

Run the relevant regression suite through `./scripts/test.sh`, including
`tests/test_outbound_attachments.py`, native media snapshot tests, and existing
media-renderer tests. In an authenticated browser, request a real assistant tool
execution that creates a text file and emits text plus PNG tokens. Verify both
cards, image dimensions, downloaded bytes/hashes, reload and A→B→A session reopen.
Verify a second profile with disposable sessions and synthetic files, including
unauthenticated, wrong-session, cross-profile, traversal, symlink, hidden-file,
active-content and missing-snapshot refusals. Do not use real secrets as fixtures.
