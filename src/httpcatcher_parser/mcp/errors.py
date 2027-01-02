"""Safe, fixed error messages for the MCP transport."""


class ToolError(ValueError):
    """Only raise with a literal message that contains no captured or caller data."""


class UnknownRequest(ToolError):
    def __init__(self):
        super().__init__("Unknown request ID. Repeat search_requests to obtain a current ID.")
