# SPDX-License-Identifier: GPL-3.0-only
"""H-4 real-engine acceptance, explicitly invoked by H1/H2, never by H0."""
import asyncio
import os
import json
import socket
import struct
import pathlib
import tempfile
import unittest

from player import bundle as B
from player.core import PlayerCore
from player.engine_proc import EngineProcess
from player.run import engine_argv
from player.server import ApiServer
from player.state import StateStore
from tests import apiclient as api
from tests.helpers import TempBundle
from tests import test_api as contract
V = contract.V


class RealEngine(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        binary = pathlib.Path(os.environ["WIRESCAPE_ENGINE"]).resolve()
        self.assertTrue(binary.is_file(), binary)
        self.bundle_dir = TempBundle()
        self.addCleanup(self.bundle_dir.cleanup)
        self.state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.state_dir.cleanup)
        self.bundle = B.load(self.bundle_dir.root)
        self.store = StateStore(pathlib.Path(self.state_dir.name))
        self.engines = []
        self.binary = binary

        class RecordingEngine(EngineProcess):
            def __init__(eng):
                super().__init__(str(binary), engine_argv(
                    pathlib.Path(self.state_dir.name),
                    ["--null-audio", *getattr(self, "extra_engine_args", [])],
                    self.bundle.config.get("osc", {}).get("controlPort", 0)))
                eng.commands = []
                eng.command_times = []
                eng.status_by_gen = None
                eng.load_gen = None

            def _dispatch(eng, msg):
                if msg.get('session') == eng.session and msg.get('type') == 'status':
                    eng.status_by_gen = (msg.get('gen'), msg['status'].get('osc', {}))
                super()._dispatch(msg)

            async def request(eng, msg):
                eng.commands.append(msg)
                eng.command_times.append(asyncio.get_running_loop().time())
                reply = await super().request(msg)
                if msg['type'] == 'loadGraph' and reply.get('ok'):
                    eng.load_gen = reply['gen']
                return reply

        def factory():
            engine = RecordingEngine()
            self.engines.append(engine)
            return engine

        self.factory = factory
        await self.start_player()

    async def start_player(self):
        self.core = PlayerCore({self.bundle.name: self.bundle}, self.factory,
                               store=self.store, initial=self.store.load(),
                               control_port=self.bundle.config.get("osc", {}).get("controlPort", 0))
        self.server = ApiServer(self.core, port=0)
        self.port = await self.server.start()
        self.addAsyncCleanup(self.server.close)
        self.addAsyncCleanup(self.core.close)
        await self.core.start()
        state = await self.state()
        self.assertEqual(state["engine"]["state"], "running")
        self.assertIsNotNone(state["current"]["index"], state)
        self.assertIsNone(state["current"]["error"], state)

    async def state(self):
        doc = await api.get_state(self.port)
        V["state"].validate(doc)
        return doc

    async def cmd(self, **cmd):
        V["command"].validate(cmd)
        reply = await api.command(self.port, cmd)
        V["reply"].validate(reply)
        return reply

    async def ok(self, **cmd):
        reply = await self.cmd(**cmd)
        self.assertTrue(reply["ok"], reply)
        return reply["result"]

    # Execute the same API contract cases used against the fake. Cases that
    # inspect fake internals or require the not-yet-pinned controller stream
    # are covered by real-engine witnesses separately.
    test_stream_starts_with_state = contract.Endpoints.test_stream_starts_with_state
    test_http_errors = contract.Endpoints.test_http_errors
    test_unknown_and_malformed_commands = contract.Endpoints.test_unknown_and_malformed_commands
    test_select_next_prev = contract.Commands.test_select_next_prev
    test_set_any_target_not_in_player_json = contract.Commands.test_set_any_target_not_in_player_json
    test_set_unresolved_macro_is_not_found = contract.Commands.test_set_unresolved_macro_is_not_found
    test_reset = contract.Commands.test_reset
    test_params_list = contract.Commands.test_params_list
    test_bundle_commands = contract.Commands.test_bundle_commands
    test_stage_gated_commands = contract.Commands.test_stage_gated_commands

    async def test_real_param_and_mod_amount(self):
        await self.ok(type="select", index=5)
        r = await self.ok(type="set", control="cutoff", value=1234)
        self.assertEqual(r["key"], "param:2:cutoff")
        r = await self.ok(type="set", control="wob", norm=1.0)
        self.assertEqual(r["value"], 1)
        self.assertEqual((await self.state())["controls"]["cutoff"]["value"], 1234)
        self.assertEqual((await self.state())["controls"]["wob"]["value"], 1)

    async def test_real_device_off_contract(self):
        for kind in ("audio", "midi"):
            result = await self.ok(type=kind + ".devices")
            self.assertIsInstance(result["devices"], list)
        # Configuration-only rate and block size with the null sink.
        await self.ok(type="audio.buffer", frames=128)
        await self.ok(type="audio.rate", hz=44100)
        # Never select or enable an actual device in CI.
        r = await self.cmd(type="audio.select", deviceId="missing")
        self.assertFalse(r["ok"], r)
        await self.ok(type="panic")

    async def test_real_engine_restart_command(self):
        old = self.engines[-1]
        await self.ok(type="engine.restart")
        await self.until(lambda s: s["engine"]["restarts"] == 1 and s["engine"]["state"] == "running"
                         and len(self.engines) == 2 and not s["current"]["switching"]
                         and any(c["type"] == "loadGraph" for c in self.engines[-1].commands))
        self.assertNotEqual(self.engines[-1].pid, old.pid)

    async def until(self, predicate, timeout=10):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if predicate(await self.state()):
                return
            await asyncio.sleep(0.05)
        self.fail("real engine did not reach the expected state")

    async def test_real_contract_commands_and_events(self):
        async with api.Events(self.port) as events:
            kind, data = await events.next()
            V["event"].validate({"event": kind, "data": data})
            self.assertEqual(kind, "state")
            await self.ok(type="select", index=2)
            await self.ok(type="set", control="tempo", value=138)
            seen = set()
            for _ in range(60):
                kind, data = await events.next()
                V["event"].validate({"event": kind, "data": data})
                seen.add(kind)
                if {"state", "values", "status"} <= seen:
                    break
            self.assertTrue({"state", "values", "status"} <= seen, seen)
        await self.ok(type="params.list")
        await self.ok(type="reset", control="tempo")
        await self.ok(type="panic")
        await self.ok(type="bundle.list")
        await self.ok(type="bundle.check", name=self.bundle.name)
        await self.ok(type="config.get")
        await self.ok(type="audio.devices")
        await self.ok(type="midi.devices")
        for cmd in ({"type": "select", "index": 999},
                    {"type": "fake.inject", "what": "engineCrash"},
                    {"type": "config.put", "json": {}}):
            V["command"].validate(cmd)
            reply = await api.command(self.port, cmd)
            V["reply"].validate(reply)
            self.assertFalse(reply["ok"], reply)

    async def test_pg1_restart_reloads_composed_values(self):
        await self.ok(type="select", index=2)
        result = await self.ok(type="set", control="tempo", value=140)
        old = self.engines[-1]
        await old.kill()
        await self.until(lambda s: s["engine"]["restarts"] == 1 and
                         s["engine"]["state"] == "running" and not s["current"]["switching"] and
                         len(self.engines) == 2 and any(c["type"] == "loadGraph" for c in self.engines[-1].commands))
        requests = self.engines[-1].commands
        self.assertIn("controllerStream", self.core.engine_info["capabilities"])
        expected = ["controllerStream", "loadGraph"]
        self.assertEqual([c["type"] for c in requests], expected)
        patch = requests[-1]["patch"]
        self.assertEqual(B.find_module(patch, 1)["parameters"]["bpm"], result["value"])
        self.assertEqual((await self.state())["current"]["index"], 2)

    async def test_p1e_scripted_controller_and_matched_osc(self):
        # H-14 covers the mapped raw-parameter path.
        await self.core.close()
        await self.server.close()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        patch_path = self.bundle_dir.root / "patches/basics-01-first-tone.json"
        patch = json.loads(patch_path.read_text())
        patch["modules"].append({"id": 9, "module": "osc.in", "config": {
            "port": port, "rows": [{"pattern": "/h14/witness", "enabled": True}]}})
        patch_path.write_text(json.dumps(patch))
        config = {"format": "wirescape.player", "version": 1,
                  "setlist": [{"patch": "patches/basics-01-first-tone.json",
                               "program": program, "controls": [
                                   {"id": "pitch", "target": {"param": {"module": 2, "param": "frequency"}}}]}
                              for program in (0, 17, 18, 19)],
                  "hardware": [{"source": {"midi": {"device": "*", "channel": 16, "cc": 3}},
                                "control": "pitch"}],
                  "programChange": {"enabled": True, "device": "*", "channel": 16,
                                    "debounceMs": 500}}
        (self.bundle_dir.root / "player.json").write_text(json.dumps(config))
        self.bundle = B.load(self.bundle_dir.root)
        self.extra_engine_args = ["--scripted-midi"]
        await self.start_player()
        engine = self.engines[-1]
        self.assertIn("controllerStream", self.core.engine_info["capabilities"])
        self.assertEqual([c["type"] for c in engine.commands[:2]],
                         ["controllerStream", "loadGraph"])
        # The subscription emits a one-shot PC 17,18,19 burst. Wait for it,
        # return to entry 0, then repeat with the SSE observer attached.
        await self.until(lambda s: s["current"]["index"] == 3 and not s["current"]["switching"])
        await self.ok(type="select", index=0)
        await self.ok(type="reset", control="pitch")
        async with api.Events(self.port, controller=True) as events:
            self.assertEqual((await events.next())[0], "state")
            start = len(engine.commands)
            before = asyncio.get_running_loop().time()
            ack = await engine.request({"type": "controllerStream",
                                        "kinds": ["cc", "note", "osc", "pc"]})
            self.assertTrue(ack["ok"], ack)
            pcs = []
            moved = False
            async with asyncio.timeout(5):
                while not moved or pcs != [17, 18, 19]:
                    kind, data = await events.next()
                    V["event"].validate({"event": kind, "data": data})
                    if kind == "controller":
                        pcs.extend(e["program"] for e in data["events"]
                                   if e["kind"] == "pc" and e["channel"] == 16)
                    elif kind == "values":
                        value = data["values"].get("param:2:frequency")
                        if value and abs(value["norm"] - 99 / 127) < 1e-5:
                            moved = True
            await self.until(lambda s: s["current"]["index"] == 3 and not s["current"]["switching"])
            loads = [i for i in range(start, len(engine.commands))
                     if engine.commands[i]["type"] == "loadGraph"]
            self.assertEqual(len(loads), 1, engine.commands[start:])
            self.assertGreaterEqual(engine.command_times[loads[0]] - before, .5)
            # A previous graph may report the same port. Wait for the new
            # generation before sending the single datagram (no retry).
            await self.until(lambda s: engine.status_by_gen is not None
                             and engine.status_by_gen[0] == engine.load_gen
                             and any(route["port"] == port and route["state"] == "listening"
                                     and route["bind"] == "127.0.0.1"
                                     for route in engine.status_by_gen[1].get("routes", [])))
            def padded(value):
                raw = value.encode() + bytes(1)
                return raw + bytes(1) * (-len(raw) % 4)
            packet = padded("/h14/witness") + padded(",f") + struct.pack(">f", .5)
            self.assertEqual(packet, b"/h14/witness" + bytes(4) + b",f" + bytes(2) + struct.pack(">f", .5))
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.sendto(packet, ("127.0.0.1", port))
            async with asyncio.timeout(5):
                data = await events.until("controller", lambda d: any(
                    e["kind"] == "osc" and e["address"] == "/h14/witness" for e in d["events"]))
            V["event"].validate({"event": "controller", "data": data})
            event = next(e for e in data["events"]
                         if e["kind"] == "osc" and e["address"] == "/h14/witness")
            self.assertIs(event["matched"], True)
            self.assertEqual(event["args"], [.5])
            self.assertEqual(event["port"], port)

    async def test_scripted_cc_reaches_macro_and_values(self):
        self.assertIsNotNone(self.core.catalogue.param("essentials.macro", "knob1"),
                             "the pinned engine must advertise the promoted Macro")
        await self.core.close()
        await self.server.close()
        patch_rel = "patches/basics-01-first-tone.json"
        patch_path = self.bundle_dir.root / patch_rel
        patch = json.loads(patch_path.read_text())
        patch["modules"].append({"id": 9, "module": "essentials.macro", "version": 1,
                                 "parameters": {"knob1": 0}})
        patch_path.write_text(json.dumps(patch))
        config = {
            "format": "wirescape.player", "version": 1,
            "setlist": [{"patch": patch_rel, "controls": [
                {"id": "macro", "target": {"macro": {"page": 1, "knob": 1}}}]}],
            "hardware": [{"source": {"midi": {"device": "*", "channel": 16, "cc": 3}},
                          "control": "macro"}],
        }
        (self.bundle_dir.root / "player.json").write_text(json.dumps(config))
        self.bundle = B.load(self.bundle_dir.root)
        self.extra_engine_args = ["--scripted-midi"]
        await self.start_player()
        engine = self.engines[-1]
        key = "param:9:knob1"
        expected = 99 / 127
        async with api.Events(self.port, controller=True) as events:
            self.assertEqual((await events.next())[0], "state")
            start = len(engine.commands)
            ack = await engine.request({"type": "controllerStream",
                                        "kinds": ["cc", "note", "osc", "pc"]})
            self.assertTrue(ack["ok"], ack)
            seen_cc = seen_value = False
            async with asyncio.timeout(5):
                while not (seen_cc and seen_value):
                    kind, data = await events.next()
                    V["event"].validate({"event": kind, "data": data})
                    if kind == "controller":
                        seen_cc |= any(e["kind"] == "cc" and e["channel"] == 16
                                       and e["controller"] == 3 and e["value"] == 99
                                       for e in data["events"])
                    if kind == "values" and key in data["values"]:
                        value = data["values"][key]
                        if abs(value["norm"] - expected) < 1e-5:
                            self.assertAlmostEqual(value["value"], expected, places=5)
                            seen_value = True
        writes = [c for c in engine.commands[start:] if c["type"] == "setParam"
                  and c["moduleId"] == 9 and c["paramId"] == "knob1"]
        self.assertTrue(writes, engine.commands[start:])
        self.assertAlmostEqual(writes[-1]["value"], expected, places=5)

    async def test_p1e2_control_port_survives_graph_switch(self):
        # A111: the launch-only control listener is engine-owned and has no
        # patch OSC rows. The old P1-e pin fails this capability assertion.
        self.assertIn("controllerStream.controlPort", self.core.engine_info["capabilities"])
        await self.core.close()
        await self.server.close()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        config = {"format": "wirescape.player", "version": 1,
                  "osc": {"controlPort": port},
                  "setlist": [{"patch": "patches/basics-01-first-tone.json",
                               "controls": [{"id": "pitch", "target": {
                                   "param": {"module": 2, "param": "frequency"}}}]}
                              for _ in range(2)],
                  "hardware": [{"source": {"osc": {"address": "/h15/pitch"}},
                                "control": "pitch"}]}
        (self.bundle_dir.root / "player.json").write_text(json.dumps(config))
        self.bundle = B.load(self.bundle_dir.root)
        self.extra_engine_args = []
        await self.start_player()
        engine = self.engines[-1]
        pid = engine.pid

        def padded(value):
            raw = value.encode() + bytes(1)
            return raw + bytes(1) * (-len(raw) % 4)

        async with api.Events(self.port, controller=True) as events:
            self.assertEqual((await events.next())[0], "state")
            for index, norm in ((0, .25), (1, .75)):
                await self.ok(type="select", index=index)
                await self.until(lambda s: engine.status_by_gen is not None
                                 and engine.status_by_gen[0] == engine.load_gen
                                 and any(route.get("module") == "control"
                                         and route["port"] == port
                                         and route["state"] == "listening"
                                         and route["bind"] == "127.0.0.1"
                                         for route in engine.status_by_gen[1].get("routes", [])))
                packet = padded("/h15/pitch") + padded(",f") + struct.pack(">f", norm)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                    sender.sendto(packet, ("127.0.0.1", port))
                async with asyncio.timeout(5):
                    data = await events.until("controller", lambda d: any(
                        e["kind"] == "osc" and e["address"] == "/h15/pitch"
                        and e["args"] == [norm] for e in d["events"]))
                V["event"].validate({"event": "controller", "data": data})
                event = next(e for e in data["events"]
                             if e["kind"] == "osc" and e["address"] == "/h15/pitch"
                             and e["args"] == [norm])
                self.assertIs(event["matched"], False)
                self.assertEqual(event["port"], port)
                await self.until(lambda s: abs(s["controls"]["pitch"]["norm"] - norm) < 1e-5)
                self.assertEqual(engine.pid, pid)
        await self.core.close()
        self.assertEqual(engine.proc.returncode, 0)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as released:
            released.bind(("127.0.0.1", port))

    async def test_pg3_and_pg7_api_switches_with_sse_disconnect(self):
        count = int(os.environ.get("WIRESCAPE_SWITCH_COUNT", "50"))
        self.assertIn(count, (50, 200))
        await self.ok(type="select", index=2)
        pid = self.engines[-1].pid
        for i in range(count):
            # Repeatedly leave and return to the running clocked groove.
            target = 3 if i % 2 == 0 else 2
            async with api.Events(self.port) as events:
                kind, data = await events.next()
                V["event"].validate({"event": kind, "data": data})
                switch = asyncio.create_task(self.ok(type="select", index=target))
                await asyncio.sleep(0)
            self.assertEqual((await switch)["index"], target)
            self.assertEqual((await self.state())["current"]["index"], target)
            self.assertEqual(self.engines[-1].pid, pid)
        self.assertEqual((await self.state())["engine"]["restarts"], 0)

    async def test_pg5_saved_and_good_state_restore(self):
        await self.ok(type="select", index=2)
        result = await self.ok(type="set", control="tempo", value=135)
        await self.core.close()
        await self.server.close()
        await self.start_player()
        self.assertEqual((await self.state())["current"]["index"], 2)
        self.assertEqual((await self.state())["controls"]["tempo"]["value"], result["value"])
        await self.core.close()
        await self.server.close()
        good = self.store.good_path.read_bytes()
        self.store.path.write_text("{")
        await self.start_player()
        self.assertEqual((await self.state())["current"]["index"], 2)
        self.assertEqual(self.store.good_path.read_bytes(), good)


if __name__ == "__main__":
    unittest.main()
