"""End-to-end JSON-RPC over localhost with isolated storage and synthetic identities."""
import base64
from contextlib import closing
import json
import os
from pathlib import Path
from queue import Queue, Empty
import secrets
import subprocess
import sys
from threading import Thread
import time
import unittest
from unittest.mock import patch

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from diet_assets import CATALOG
from diet_config import DietConfig
from tests.diet_test_permissions import private_temp


SOURCE = Path(__file__).resolve().parents[1] / "src"
# This launches the repository server and picks a free port atomically, with no operator services.
SERVE = """
import socket
import sys
from threading import Thread
import uvicorn
from server import mcp
sock = socket.socket()
sock.bind(('127.0.0.1', 0))
port = sock.getsockname()[1]
app = mcp.streamable_http_app(stateless_http=True, json_response=True)
print(port, flush=True)
server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level='error'))
def stop_on_input():
    sys.stdin.readline()
    server.should_exit = True
Thread(target=stop_on_input, daemon=True).start()
server.run(sockets=[sock])
"""


class DietMCPTests(unittest.TestCase):
    def setUp(self):
        tmp = private_temp()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = self.root / "private"
        self.private.mkdir(mode=0o700)
        self.database = self.private / "diet.sqlite3"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        public.update(kid="synthetic", use="sig", alg="RS256")
        (self.root / "keys.json").write_text(json.dumps({"keys":[public]}))
        (self.root / "mac").write_bytes(base64.b64encode(secrets.token_bytes(32)))
        if os.name == "posix":
            (self.root / "mac").chmod(0o600)
        self.issuer = "https://example.invalid"
        settings = {"issuer":self.issuer, "audience":"local-test", "subject":"synthetic-owner",
                    "database":str(self.database), "jwks_file":str(self.root / "keys.json"),
                    "signing_key_file":str(self.root / "mac")}
        cfg = self.root / "config.json"
        cfg.write_text(json.dumps(settings))
        self.env = {**os.environ, "PYTHONPATH":str(SOURCE), "MCP_DB_PATH":str(self.root / "settings.sqlite3"),
                    "LKH_NATIVE_MODE":"0", "LKH_DIET_ENABLED":"1", "LKH_DIET_CONFIG":str(cfg)}
        self.process = None
        self.addCleanup(self.stop)

    def start(self, *, enabled=True):
        env = {**self.env, "LKH_DIET_ENABLED":"1" if enabled else "0"}
        self.process = subprocess.Popen([sys.executable, "-c", SERVE], cwd=self.root, env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True)
        ready = Queue()
        Thread(target=lambda: ready.put(self.process.stdout.readline()), daemon=True).start()
        try:
            port = int(ready.get(timeout=25).strip())
        except (Empty, ValueError):
            self.fail("Isolated MCP subprocess did not start")
        self.url = f"http://127.0.0.1:{port}/mcp"
        deadline = time.monotonic() + 12
        while True:
            try:
                self.rpc("initialize", {"protocolVersion":"2025-11-25","capabilities":{},
                                        "clientInfo":{"name":"diet-test","version":"1"}})
                break
            except httpx.ConnectError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def stop(self):
        if self.process:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=6)
            self.process.stdout.close()
            self.process = None

    def token(self, sub="synthetic-owner", **extra):
        now = int(time.time())
        claims = {"iss":self.issuer, "sub":sub, "aud":"local-test", "exp":now+360,
                  "iat":now, "email":"person@example.invalid", "type":"app", **extra}
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid":"synthetic"})

    def rpc(self, method, params, token=None):
        headers = {"Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2025-11-25"}
        if token:
            headers["Cf-Access-Jwt-Assertion"] = token
        with httpx.Client(trust_env=False,timeout=12) as client:
            response = client.post(self.url, headers=headers,
                                   json={"jsonrpc":"2.0","id":1,"method":method,"params":params})
        response.raise_for_status()
        return response.json()["result"]

    def call(self, name, args, token=None):
        wire = self.rpc("tools/call", {"name":"diet_" + name,"arguments":args}, token)
        data = wire["structuredContent"]
        self.assertEqual(json.loads(wire["content"][0]["text"]), data)
        self.assertEqual(wire.get("isError", False), not data["success"])
        return data

    def test_disabled_preserves_existing_discovery(self):
        self.start(enabled=False)
        names = {t["name"] for t in self.rpc("tools/list", {})["tools"]}
        self.assertIn("oracle_select_dual", names)
        self.assertFalse(any(n.startswith("diet_") for n in names))
        self.assertFalse(self.database.exists())

    def test_personal_records_survive_restart_and_other_principals_are_denied(self):
        self.start()
        names = {t["name"] for t in self.rpc("tools/list", {})["tools"]}
        self.assertTrue(set(CATALOG["tools"]).issubset(names))
        self.assertIn("oracle_select_dual", names)
        for token, code in [(None,"UNAUTHENTICATED"),(self.token("other"),"FORBIDDEN"),
                            (self.token(aud="wrong"),"UNAUTHENTICATED"),
                            (self.token(exp=int(time.time())-1),"UNAUTHENTICATED"),
                            (self.token(common_name="service"),"FORBIDDEN")]:
            self.assertEqual(self.call("get_profile", {}, token)["error"]["code"], code)
        self.assertFalse(self.database.exists())
        token = self.token()
        with patch.dict(os.environ, self.env):
            DietConfig.from_env().store().initialize()
        meal = {"day":"2030-05-12","slot":"lunch","menu":"synthetic","confirmed":True,
                "items":[{"item_id":"i","name":"test","nutrition":{"food_kcal":{"value":450,
                "origin":"label"}},"alcohol":None}]}
        args = {"request_key":"one","source":"synthetic","source_key":"one","data":meal}
        saved = self.call("save_meal", args, token)
        self.assertTrue(saved["success"], saved)
        self.assertEqual(self.call("save_meal", args, token), saved)
        self.stop()
        self.start()
        restored = self.call("get_context", {"as_of":"2030-05-12"}, self.token())
        self.assertTrue(restored["success"], restored)
        self.assertEqual(restored["data"]["meals"]["items"][0]["id"], saved["data"]["id"])
        self.assertEqual(restored["data"]["mean_intake"]["total_kcal"]["value"], 450)
        invalid = self.call("get_meals", {"owner_id":"private-invalid-marker"}, self.token())
        self.assertEqual(invalid["error"]["code"], "VALIDATION")
        self.assertNotIn("private-invalid-marker", json.dumps(invalid))
        # An invalid envelope is rejected before the tool or its input schema can run.
        with httpx.Client(trust_env=False) as client:
            bad = client.post(self.url, headers={"Accept":"application/json, text/event-stream",
                              "Cf-Access-Jwt-Assertion":token,"MCP-Protocol-Version":"2025-11-25"},
                              json={"jsonrpc":"2.0","id":1,"method":{"synthetic-secret-marker":1},
                                    "params":{"name":"diet_save_meal","arguments":{}}})
        self.assertEqual(bad.status_code, 400)
        self.assertNotIn("synthetic-secret-marker", bad.text)

    def test_every_tool_over_stateless_http_and_safe_operational_logs(self):
        with patch.dict(os.environ, self.env):
            DietConfig.from_env().store().initialize()
        self.start()
        day = "2030-04-15"
        token = self.token()
        called = set()

        def invoke(name, arguments):
            called.add("diet_" + name)
            result = self.call(name, arguments, token)
            self.assertTrue(result["success"], (name, result.get("error")))
            return result["data"]

        def create(name, data):
            return invoke(name, {"source":"fixture", "source_key":name, "request_key":name, "data":data})

        def change(name, saved, data):
            return invoke(name, {"id":saved["id"], "expected_revision":saved["revision"],
                                 "request_key":name, "reason":"fixture correction", "data":data})

        private_marker = "synthetic-private-meal-marker"
        invoke("update_profile", {"data":{"management_status":"active","guidance":"fixture"},
                                  "request_key":"profile","reason":"start","expected_revision":0})
        self.assertEqual(invoke("get_profile", {})["revision"], 1)
        create("update_goals", {"effective_from":day, "daily_kcal":2000,"reason":"fixture"})
        self.assertEqual(invoke("get_goals", {"as_of":day})["active"]["data"]["daily_kcal"],2000)
        meal = {"day":day, "slot":"lunch", "menu":private_marker, "confirmed":True,
                "items":[{"item_id":"i","name":"fixture","alcohol":None,
                          "nutrition":{"food_kcal":{"value":400,"origin":"label"}}}]}
        m = create("save_meal", meal)
        meal["items"][0]["nutrition"]["food_kcal"]["value"] = 550
        change("update_meal", m, meal)
        body = {"device_key":"scale-A","device_label":"synthetic","at":day+"T06:30:00+09:00",
                "weight_kg":{"value":75,"origin":"device"}}
        b = create("save_body_measurement", body)
        body["weight_kg"]["value"] = 74
        change("update_body_measurement", b, body)
        create("save_exercise", {"day":day,"type":"walk","duration_min":30,"exercise_kcal":300,
                                 "origin":"user","source_label":"synthetic"})
        invoke("upsert_daily_activity", {"data":{"day":day, "total_kcal":2000, "steps":6000,
               "origin":"device","source_label":"fixture"}, "request_key":"act","expected_revision":0,
               "reason":"fixture"})
        create("save_sleep", {"start":"2030-04-14T22:00:00+09:00", "end":day+"T06:00:00+09:00",
               "asleep_min":450,"origin":"device","source_label":"fixture"})
        create("save_health_note", {"day":day,"category":"restriction","evidence":"user_report",
               "description":"fixture note","status":"active"})
        create("save_weekly_menu", {"start":day,"end":day,"days":[{"day":day,
               "items":[{"name":"planned fixture"}]}]})
        period = {"from":day,"to":day}
        for getter in ("get_meals","get_body_measurements","get_exercises","get_daily_activity",
                       "get_sleep","get_health_notes","get_weekly_menu"):
            self.assertEqual(len(invoke(getter, period)["items"]), 1, getter)
        self.assertEqual(invoke("get_daily_summary", {"day":day})["balance_kcal"]["value"], -1450)
        for name, args in [("get_weekly_summary", {"week_of":day}),("get_monthly_summary", {"month":"2030-04"})]:
            self.assertEqual(invoke(name, args)["mean_daily_intake"]["total_kcal"]["value"],550)
        self.assertEqual(invoke("get_energy_balance", period)["cumulated_kcal"]["value"],-1450)
        self.assertEqual(invoke("get_weight_trend", period)["items"][0]["mean_weight_7d"]["value"],74)
        self.assertEqual(invoke("get_context", {"as_of":day})["active_restrictions"]["coverage"]["total"],1)
        rows = invoke("export_records", {})["records"]
        self.assertEqual(len(rows), 9)
        preview = invoke("import_records", {"mode":"dry_run","batch":{"schema_version":1,"records":rows}})
        self.assertEqual(preview["counts"]["duplicate"],9)
        self.assertEqual(called, set(CATALOG["tools"]))
        self.stop()
        import sqlite3
        with closing(sqlite3.connect(self.env["MCP_DB_PATH"])) as db:
            events = db.execute("SELECT * FROM operation_events").fetchall()
            self.assertTrue(events)
            self.assertNotIn(private_marker, str(events))
            self.assertNotIn(token, str(events))
