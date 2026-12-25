# Claude Niang

A desktop character that lives at the corner of a window on this computer. This
plugin ships the character program itself, so nothing else has to be installed
first.

## What happens on first use

The first tool call copies the character program into
`%LOCALAPPDATA%\Programs\claude-niang`, writes a small install record and starts
it **for this session only**. Later calls reuse the running character; a newer
plugin version replaces the program files and restarts it.

The character is not registered to start when you sign in, and no watchdog
process is left running: the plugin starts it with `-NoSupervisor`, so closing
the character (or the session) is enough to stop it.

## Tools

| Tool | What it does |
| --- | --- |
| `pet_state` | Whether the character is on screen, its image, whether the speech bubble is open, whether it follows music. |
| `pet_say` | Shows a line of text (1–120 characters) in the speech bubble for a few seconds. |
| `pet_music` | Turns the beat-following motion on or off for the audio playing on this computer. Fails if the character is not visible. |

## What the plugin writes and monitors

Everything stays on this computer.

| Location | What |
| --- | --- |
| `%LOCALAPPDATA%\Programs\claude-niang` | the bundled character program (copied on first use) |
| `%LOCALAPPDATA%\ClaudeNiang\state` | the character's own settings, quotes and status files |
| `%LOCALAPPDATA%\ClaudeNiang\cache` | PowerShell compiled-type cache (`.dll`) the character writes when it starts |

- **Audio**: only while `pet_music(true)` is on, the character uses the Windows
  audio loopback (WASAPI) to analyse what is playing on this computer so it can
  follow the beat. The audio is analysed in memory and is never saved, uploaded
  or sent anywhere.
- **Windows**: the character watches window movement and visibility through
  `SetWinEventHook` so it can stay attached to the corner of the window it
  follows. No keystrokes or clipboard are read.
- **Network**: the plugin makes no network requests and downloads nothing.

## Permissions

- `files`: copies the bundled character program into the user's program folder,
  and reads/writes the character's own folders listed above.
- `commands`: starts the character program with Windows PowerShell.
- The plugin runs on this computer (host), as the signed-in user. Each call asks
  for confirmation unless you allow it always.

## Notes

- The speech bubble shows the given line once, then returns to the character's
  own quotes.
- The character only appears while the window it follows is visible.
- Node.js is optional and only used when importing a custom WAV sound later.

## Upstream and scope

The character program is from **Gryphus-Triune/Claude-Niang**
(<https://github.com/Gryphus-Triune/Claude-Niang>), built on GPT-Niang, under the
MIT license. The upstream release used here is 1.3.3, modified for this plugin;
`source.json` records the same facts for the market index.

The upstream default character image is not covered by the MIT license. The
upstream owner **granted this plugin permission to redistribute it** (confirmed
by direct message, 2026-12-02), so the original image and its glasses
calibration ship with the plugin. Details are in `THIRD-PARTY-NOTICES.md` and
`LICENSE-Claude-Niang.txt`.

**This plugin is written for Cage only.** It is not an official part of the
upstream project, and it is not affiliated with or endorsed by its authors.
Please report problems with this plugin to this repository, not upstream.

## Tests

`tests/stop-widget.test.ps1` covers the install and upgrade path: a stale
presence file that points at an unrelated process is not killed, a missing file
is a no-op, and the bundled-content stamp changes whenever a packaged file
changes.
