"""Redact SDK envelope validation diagnostics before they leave the private listener."""
import json


class PrivateEnvelopeErrors:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("method") != "POST"
                or scope.get("path", "").rstrip("/") != "/mcp"):
            return await self.app(scope, receive, send)

        start = None
        body = bytearray()

        async def filtered(message):
            nonlocal start
            if message["type"] == "http.response.start" and message["status"] == 400:
                start = message
                return
            if start is None or message["type"] != "http.response.body":
                return await send(message)
            body.extend(message.get("body", b""))
            if message.get("more_body"):
                return
            output = bytes(body)
            try:
                parsed = json.loads(output)
                error = parsed["error"]
                if error["code"] in (-32700, -32602) and error["message"].startswith(("Parse error", "Validation error")):
                    error = {"code": error["code"], "message": "Invalid JSON-RPC envelope"}
                    output = json.dumps({"jsonrpc":"2.0","id":None,"error":error}).encode()
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
            headers = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"]
            await send({**start, "headers": [*headers, (b"content-length", str(len(output)).encode())]})
            await send({"type":"http.response.body", "body":output})

        await self.app(scope, receive, filtered)
