# Koda GPUI source

Vendored from zed-industries/gpui commit
`72729192efec27c9f1072f5fba3c272dc38ee2fa`, the exact revision selected
by Zed v1.33.0. All Koda GPUI dependencies use this workspace so their types
and platform implementations stay unified.

Local changes carried from Koda main:

- List uniform height hints survive resize, reset and appended items.
- List wheel input rebases after stream splices, including bottom-aligned tail scrolling.
- macOS native titlebar buttons can be centered within Koda's custom titlebar.
- The hang monitor shutdown test waits for the real worker thread's wakeup.

The benchmark permission-error tolerance is already present upstream.
The GPUI workspace is excluded from the application workspace; format and run
its list/hang regressions explicitly through its own Cargo manifest.
