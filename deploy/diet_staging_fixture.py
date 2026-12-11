"""Synthetic in-container fixture for the isolated Compose persistence test."""
import argparse
import base64
import json
import os
from pathlib import Path
import secrets
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from diet_config import DietConfig


IDENTITY = Path("/tmp/identity")
DATABASE = Path("/var/lib/diet/diet.sqlite3")
ISSUER = "https://synthetic.example.invalid"
AUDIENCE = "diet-compose-fixture"
DAY = "2030-05-12"


def serve():
    os.umask(0o077)
    # Docker creates this new, fixture-only named volume with its default mode.
    DATABASE.parent.chmod(0o700)
    IDENTITY.mkdir(mode=0o700, exist_ok=True)
    Path("/tmp/management").mkdir(mode=0o700, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (IDENTITY / "private.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    public.update(kid="fixture", use="sig", alg="RS256")
    (IDENTITY / "jwks.json").write_text(json.dumps({"keys": [public]}))
    (IDENTITY / "mac").write_bytes(base64.b64encode(secrets.token_bytes(32)))
    (IDENTITY / "config.json").write_text(json.dumps({
        "database": str(DATABASE), "issuer": ISSUER, "audience": AUDIENCE,
        "subject": "synthetic-owner", "jwks_file": str(IDENTITY / "jwks.json"),
        "signing_key_file": str(IDENTITY / "mac"),
    }))
    os.execv(sys.executable, [sys.executable, "/app/src/server.py"])


def exercise(mode):
    now = int(time.time())
    assertion = jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": "synthetic-owner",
                            "iat": now, "exp": now + 120, "email": "fixture@example.invalid",
                            "type": "app"}, (IDENTITY / "private.pem").read_bytes(),
                           algorithm="RS256", headers={"kid": "fixture"})
    client = build_opener(ProxyHandler({}))
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Cf-Access-Jwt-Assertion": assertion, "MCP-Protocol-Version": "2025-11-25"}

    def rpc(method, params):
        wire = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = Request("http://127.0.0.1:8000/mcp", data=wire, headers=headers)
        with client.open(req, timeout=12) as response:
            return json.load(response)["result"]

    def call(name, args):
        reply = rpc("tools/call", {"name": name, "arguments": args})
        body = reply["structuredContent"]
        if reply.get("isError") or not body["success"] or json.loads(reply["content"][0]["text"]) != body:
            raise RuntimeError("Synthetic MCP call failed: " + name)
        return body["data"]

    rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                       "clientInfo": {"name": "diet-persistence-fixture", "version": "1"}})
    tools = {t["name"] for t in rpc("tools/list", {})["tools"]}
    if "diet_save_meal" not in tools or "oracle_select_dual" not in tools:
        raise RuntimeError("Required tool discovery failed")
    if mode == "write":
        if DATABASE.exists():
            raise RuntimeError("Expected a fresh test volume")
        DietConfig.from_env().store().initialize()
        result = call("diet_save_meal", {"request_key": "fixture-create", "source": "fixture",
                      "source_key": "meal", "data": {"day": DAY, "slot": "lunch", "menu": "synthetic",
                      "confirmed": True, "items": [{"item_id": "sample", "name": "sample", "alcohol": None,
                      "nutrition": {"food_kcal": {"value": 450, "origin": "label"}}}]}})
        return result["id"]
    result = call("diet_get_context", {"as_of": DAY})
    section = result["meals"]
    if section["coverage"]["total"] != 1 or result["mean_intake"]["total_kcal"]["value"] != 450:
        raise RuntimeError("Synthetic context did not survive container lifecycle")
    return section["items"][0]["id"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["serve", "write", "read"])
    mode = parser.parse_args().mode
    if mode == "serve":
        serve()
    else:
        print(exercise(mode))
