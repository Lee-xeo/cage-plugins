# Mount Guardian · 映射守护

Guest plugin for [Cage](https://github.com/Lee-xeo/Claude-Cage): watches shared
project folders, reports their git health, and — for **explicitly authorized**
projects — mirrors git metadata locally and can restore it when a mapping drops.

**Users:** see [`plugin/README.md`](plugin/README.md) for install, the sidebar
page, the MCP tools, settings, and the safety model. This file is the
development/contribution guide.

## How the authorization is layered

| Layer | Behavior | Authorized by |
| --- | --- | --- |
| Watch (default) | Read-only health reporting of every shared folder | Install, zero risk |
| Mirror | Copy an authorized project's `.git` to a local mirror | Listed in Mirror projects setting |
| Restore | Refill git metadata from the mirror after a drop | Listed **and** healing enabled (off by default) |

The plugin never shares or unshares a folder itself.

## Develop

```bash
make test      # end-to-end checks in a throwaway directory (26 assertions)
make install   # copy plugin/ into the local app config directory
```

Then reload plugins in the workbench. `tests/test_guardian.py` covers identity
collision, source-aware restore, atomic switch with original kept aside,
read-only objects, worktree `.git` files, symlinked config paths,
authorization gating, and reserved-word checks.

## Architecture notes

- Single-file MCP server (`plugin/server.py`, stdlib only) over stdio JSON-RPC.
- Mirror identity = hash of the **resolved full path** (not the display name);
  two same-named repos never collide.
- Restore stages a complete copy, verifies it resolves, then switches; the
  previous `.git` is moved aside under a dated name — never `rm -rf`.
- A per-project lock serializes mirroring and restoring; the existing mount is
  re-probed (with a 5s timeout) so a dead sshfs mount is not mistaken for live.
- The workspace catalog query is an optional command (`catalog_cmd` / setting);
  absent, the report simply omits that part.

## Files

```
plugin/        the plugin shipped to the market (manifest + server + view + i18n)
plugin/README.md  end-user documentation
tests/         test_guardian.py
scripts/       install-local.sh, github_sync.py, release-market.sh
RELEASE.md     release runbook (incl. the zlib build caveat)
```

## License

MIT
