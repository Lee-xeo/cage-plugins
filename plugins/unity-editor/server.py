import os

# Both packages read their settings on import.
os.environ["UNITY_MCP_DISABLE_TELEMETRY"] = "true"
os.environ["FASTMCP_CHECK_FOR_UPDATES"] = "off"

from main import main

main()
