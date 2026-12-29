# HONOR manual listing import

Run under the operator's Windows account, via private RDP only. This opens a
separate WebView2 profile. The operator navigates, completes any site checks,
selects rows and confirms Vitebsk. No paging, session export or collector restart.
The API accepts up to 100 public rows per request, checks deadlines, status and
HVAC relevance and adds unique matches to the isolated market profile. Manager
applies its own filters. On conflict submit the selection again.

Build on Windows x64 with .NET Framework 4.8 and Edge WebView2 Runtime.
Place the two lib/net462 Core and WinForms DLLs and runtimes/win-x64/native/WebView2Loader.dll
from Microsoft.Web.WebView2 1.0.4443.33 next to build.cmd. Verify Microsoft
signatures and run build.cmd. Keep read-page.js next to BelManual.exe.
Use a private user directory outside the checkout for binaries and profile.
Provision device.bin as CurrentUser DPAPI protected ASCII (32 random bytes
encoded as lowercase hex). Set MANUAL_PAGE_KEY_SHA256 to the SHA256 hex digest
of the ASCII string only on the API. Clear it and recreate the API to revoke.
The HTTPS endpoint is pinned to the BY server address via curl --resolve.
Review this address when migrating hosts. Certificate verification is mandatory.

BelManual.exe --smoke initializes the browser without navigation.
BelManual.exe --preview page.json accepts a source and rows and only validates
them against the production profile. Exit codes 0 accepted, 1 transport or
configuration failure, 2 skipped rows, 3 browser initialization failure.
Run node --test tests/manual_page_browser.test.cjs with Playwright and Chromium.

The private DevBot credential may contain manual_message, the Telegram ID of
the operator's launcher message in that same chat. Block alerts for these two
sources reply to it. Missing or deleted messages do not prevent delivery.
Deploy both devbot.py and source_watch.py to the source-watch timer directory.
