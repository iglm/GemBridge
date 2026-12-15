# A read-only pattern for external file and network checks

Some GemBridge setups end up needing three small things that do not quite
belong in the workspace tools: look at one file, check whether a public URL
answers, or read the text of a public page. I hit this while running a
companion next to GemBridge, and the part that took the longest was not the
features themselves. It was deciding what they should refuse to do.

This note records the limits that worked for me, in case they are useful if
GemBridge ever grows something similar. It is a pattern, not a proposal to
add code as-is.

## Keep the surface read-only

One tool, a short list of actions, nothing that writes:

- `capabilities` — return the hard limits, so a client can see them before
  it asks for anything.
- `inspect_file` — metadata and a SHA-256 for one file inside the workspace
  or an explicitly authorized read root. Cap the hashed size (I used
  8 MiB) and list directories with a small cap instead of returning a tree.
- `network_diagnose` — DNS result plus HTTP status for a public URL,
  without returning the body.
- `web_read` — title and plain text from a public page, with both a byte
  cap on the download and a character cap on what comes back.

No shell, no cookies, no credentials in URLs, and no touching OAuth state
or pairings. A login wall stays a login wall: report it, do not work
around it, and do not run JavaScript to get past it.

## The checks that mattered

- Resolve the hostname and check every resulting address, not just the
  hostname string. Loopback, private, link-local and other non-public
  ranges get rejected.
- Repeat that check on every redirect, with a small redirect limit. A
  public URL that redirects to `127.0.0.1` is the classic way around a
  check that only runs once.
- For files, resolve symlinks before deciding whether a path is inside the
  allowed root, and reject the ones that escape it. Checking the path as
  typed is not enough.
- Put the caps in the tool itself, not in the prompt. Prompts drift;
  a byte limit in code does not.

## What this does not solve

It does not read pages that need a login or a real browser, and it should
not try. It also does not replace the existing security profiles — if
anything, a tool like this belongs behind the same profile switches as the
rest of the surface, and it should stay off unless someone turns it on.

I keep a small MIT-licensed implementation of this in a companion project
(`iglm/gembridge-companion-go`, `workflow_external_hands`), mainly so the
limits above are tested rather than just written down. Happy to pull any
of it over, trim this note, or drop it entirely if it is out of scope here.
