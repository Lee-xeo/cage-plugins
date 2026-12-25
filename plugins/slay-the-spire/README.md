# Slay the Spire

Control the original Slay the Spire through the separately installed [MCPTheSpire mod](https://steamcommunity.com/sharedfiles/filedetails/?id=3632714834). This bridge uses Windows and Node.js 22 or later. It has no npm dependencies.

1. Install Slay the Spire, ModTheSpire, BaseMod, and MCPTheSpire. Start the game with the mods enabled.
2. In the plugin settings, set **MCPTheSpire port** to the port in `%LOCALAPPDATA%\ModTheSpire\MCPTheSpire\config.properties`. The default is `8080`. The mod should bind to `127.0.0.1`.
3. At the main menu, reload the plugin. Use `get_screen_state` to confirm the connection.

## Permissions and data

The `network` permission is for HTTP requests to `127.0.0.1:<port>/mcp` on the Windows host. The host and path are fixed in the bridge. Tool inputs and game responses pass between the MCP client and the local mod. The mod exposes both read-only queries and actions that change the current run.

Based on the API of [ifree/MCPTheSpire](https://github.com/ifree/MCPTheSpire), an MIT-licensed mod. The bridge was tested with Steam Workshop version 1.0.2 and does not include the mod's JAR or source. The Workshop build can report `Internal error: null` when reading the death summary. Return to the main menu before retrying a state query.

Bridge author: Roger Niu ([@EnderBull](https://github.com/EnderBull)).
