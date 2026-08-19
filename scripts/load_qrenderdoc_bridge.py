"""Load the installed bridge once from qrenderdoc's --ui-python hook."""

context = globals()["pyrenderdoc"]
error = context.Extensions().LoadExtension("renderdoc_mcp_bridge")
if error:
    print(f"RenderDoc MCP Bridge failed to load: {error}")
else:
    print("RenderDoc MCP Bridge loaded")
