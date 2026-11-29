"""python3 -m unittest discover -s wallpad_screen/tests  (wallpad_addons 루트에서)"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from screen import view  # noqa: E402
from screen.link import AppLink  # noqa: E402

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 11, 29, 21, 0, tzinfo=KST)
OPTS = {
    "weather_entity": "weather.home",
    "ev_floor_entity": "sensor.ev_floor", "ev_direction_entity": "sensor.ev_dir",
    "ev_call_status_entity": "input_select.call", "ev_phase_entity": "input_select.phase",
    "ev_tracking_timer": "timer.tracking", "ev_home_floor_entity": "input_number.home",
    "meter_prefix": "sensor.wallpad_meter",
}


def st(state, attrs=None, changed=None):
    return {"state": state, "attributes": attrs or {},
            "last_changed": (changed or NOW - timedelta(hours=1)).isoformat()}


class WeatherTest(unittest.TestCase):
    def test_today_and_next_days(self):
        fc = [  # met.no daily: UTC 자정 기준 datetime
            {"datetime": "2026-11-29T03:00:00+00:00", "temperature": 8.2, "templow": -1.4, "precipitation": 0},
            {"datetime": "2026-11-30T03:00:00+00:00", "temperature": 6, "templow": -2},
            {"datetime": "2026-12-01T03:00:00+00:00", "temperature": 5, "templow": -3},
            {"datetime": "2026-12-02T03:00:00+00:00", "temperature": 7, "templow": 0},
            {"datetime": "2026-12-03T03:00:00+00:00", "temperature": 9, "templow": 1},
        ]
        w = view.weather(st("partlycloudy", {"temperature": 3.0}), fc, NOW)
        self.assertEqual(w["temp"], "3°")
        self.assertEqual(w["cond"], "구름 조금")
        self.assertEqual(w["hilo"], "최고 8° · 최저 -1°")
        self.assertEqual([d["d"] for d in w["days"]], ["월", "화", "수"])
        self.assertEqual(w["icon"], "partlycloudy")
        self.assertEqual(w["days"][0]["t"], "6° / -2°")

    def test_probability_and_missing(self):
        fc = [{"datetime": "2026-11-29T00:00:00+09:00", "temperature": 1, "templow": -5,
               "precipitation_probability": 40}]
        self.assertIn("강수 40%", view.weather(st("snowy", {"temperature": -2}), fc, NOW)["hilo"])
        self.assertEqual(view.weather(st("unavailable"), None, NOW)["temp"], "—")


class ElevatorTest(unittest.TestCase):
    def base(self, **over):
        s = {"sensor.ev_floor": st("12"), "sensor.ev_dir": st("down"), "input_select.call": st("idle"),
             "input_select.phase": st("arrived"), "timer.tracking": st("idle"),
             "input_number.home": st("7.0")}
        s.update(over)
        return s

    def test_moving(self):
        e = view.elevator(self.base(), OPTS, NOW)
        self.assertEqual((e["floor"], e["dir"], e["call"]), ("12", "down", "idle"))
        self.assertEqual(e["label"], "내려가는 중 · 우리집 7층")
        self.assertFalse(e["arrived"])
        self.assertFalse(e["keep_on"])

    def test_calling_keeps_screen_on(self):
        e = view.elevator(self.base(**{"input_select.call": st("calling"), "sensor.ev_dir": st("idle")}), OPTS, NOW)
        self.assertEqual(e["dir"], "stop")
        self.assertTrue(e["keep_on"])
        self.assertTrue(view.elevator(self.base(**{"timer.tracking": st("active")}), OPTS, NOW)["keep_on"])

    def test_arrived_only_recently_and_at_home(self):
        recent = self.base(**{"sensor.ev_floor": st("7"), "sensor.ev_dir": st("idle"),
                              "input_select.phase": st("arrived", changed=NOW - timedelta(seconds=10))})
        e = view.elevator(recent, OPTS, NOW)
        self.assertTrue(e["arrived"])
        self.assertEqual(e["label"], "도착했어요")
        old = dict(recent, **{"input_select.phase": st("arrived", changed=NOW - timedelta(minutes=5))})
        self.assertFalse(view.elevator(old, OPTS, NOW)["arrived"])

    def test_basement_and_unavailable(self):
        self.assertEqual(view.elevator(self.base(**{"sensor.ev_floor": st("B1")}), OPTS, NOW)["floor"], "B1")
        self.assertEqual(view.elevator(self.base(**{"sensor.ev_floor": st("unavailable")}), OPTS, NOW)["floor"], "—")


class MeterTest(unittest.TestCase):
    def test_tiles_from_real_attributes(self):
        p = "sensor.wallpad_meter"
        s = {
            f"{p}_elec_month": st("298.0", {"month": 298.0, "unit": "kWh", "name": "전기", "prev_month": 324.0,
                                            "projected": 311.786, "projected_cost": 51920, "cost": 49000}),
            f"{p}_hotwater_month": st("3.92", {"month": 3.92, "unit": "m3", "name": "온수", "prev_month": 3.0,
                                                "projected": 4.1, "projected_cost": 27470}),
            f"{p}_gas_month": st("0.0", {"month": 0.0, "unit": "m3", "name": "가스", "prev_month": 0.0,
                                          "projected": 0.0, "projected_cost": 1250}),
            f"{p}_cost_total": st("142263", {"월말 예상": 148298, "지난달": 101974}),
        }
        m = view.meter(s, p)
        names = [t["name"] for t in m["tiles"]]
        self.assertEqual(names, ["전기", "온수", "가스"])  # 화면 순서, 없는 항목은 빠짐
        e = m["tiles"][0]
        self.assertEqual((e["value"], e["delta"], e["trend"], e["sub"]), ("298 kWh", "-4%", "down", "예상 5.2만원"))
        h = m["tiles"][1]
        self.assertEqual((h["value"], h["delta"], h["trend"]), ("3.92 ㎥", "+37%", "up"))
        g = m["tiles"][2]
        self.assertEqual((g["value"], g["delta"], g["sub"]), ("0 ㎥", "", "예상 1,250원"))
        self.assertEqual(m["footer"], "이번달 공과금 142,263원 · 월말 예상 148,298원")

    def test_delta_rules(self):
        self.assertEqual(view.delta(324.0, 311.786), ("-4%", "down"))
        self.assertEqual(view.delta(100, 102), ("+2%", "flat"))
        self.assertEqual(view.delta(100, 190), ("+90%", "up"))
        self.assertEqual(view.delta(0.05, 0.471), ("지난달의 9.4배", "up"))  # 난방 +842% 대신
        self.assertEqual(view.delta(1, 2), ("지난달의 2배", "up"))
        self.assertEqual(view.delta(1, 12.4), ("지난달의 12배", "up"))
        self.assertEqual(view.delta(0.01, 0.5), ("", "flat"))  # 지난달이 너무 적음
        self.assertEqual(view.delta(0.0, 0.5), ("", "flat"))
        self.assertEqual(view.delta(None, 3), ("", "flat"))

    def test_won_short(self):
        self.assertEqual(view.won_short(60000), "6만원")
        self.assertEqual(view.won_short(51920), "5.2만원")
        self.assertEqual(view.won_short(None), "—")

    def test_watched(self):
        w = view.watched({**OPTS, "ev_phase_entity": ""})
        self.assertIn("sensor.wallpad_meter_elec_month", w)
        self.assertNotIn("", w)


# ---------------- 연결 프로토콜 (가짜 앱 서버) ----------------

class FakeMango:
    def __init__(self, port):
        self.port = port

    async def open_tunnel(self):  # 터널 대신 FORWARD_OK 만 찍고 기다리는 프로세스
        return await asyncio.create_subprocess_exec(
            "sh", "-c", "echo FORWARD_OK; sleep 30",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)


class LinkTest(unittest.IsolatedAsyncioTestCase):
    async def test_hello_snap_visible_cmd(self):
        got = []
        app_rx = asyncio.Queue()

        async def app(reader, writer):  # 월패드 앱 흉내
            hello = json.loads(await reader.readline())
            if hello.get("token") != "t" * 32:
                writer.close()
                return
            writer.write(b'{"t":"hello","ver":1,"visible":true}\n')
            await writer.drain()
            await app_rx.put(json.loads(await reader.readline()))  # snap
            writer.write(b'{"t":"visible","on":false}\n{"t":"cmd","id":1,"do":"ev_call"}\n')
            await writer.drain()
            await app_rx.put(json.loads(await reader.readline()))  # ack
            writer.close()

        server = await asyncio.start_server(app, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        link = None

        async def on_connect(h):
            got.append(("hello", h["visible"]))
            await link.send({"t": "snap", "data": {"ev": {"floor": "3"}}})

        async def on_msg(m):
            got.append((m["t"], m.get("on", m.get("do"))))
            if m["t"] == "cmd":
                await link.send({"t": "ack", "id": m["id"], "ok": True})

        async def on_disc():
            got.append(("disconnected", None))

        async def recover():
            pass

        link = AppLink(FakeMango(port), "t" * 32, on_connect, on_msg, on_disc, recover)
        task = asyncio.create_task(link.run())
        snap = await asyncio.wait_for(app_rx.get(), 5)
        ack = await asyncio.wait_for(app_rx.get(), 5)
        for _ in range(50):
            if ("disconnected", None) in got:
                break
            await asyncio.sleep(0.05)
        task.cancel()
        await link._close_tunnel()
        server.close()

        self.assertEqual(snap, {"t": "snap", "data": {"ev": {"floor": "3"}}})
        self.assertEqual(ack, {"t": "ack", "id": 1, "ok": True})
        self.assertEqual(got[:4], [("hello", True), ("visible", False), ("cmd", "ev_call"), ("disconnected", None)])


class FullFlowTest(unittest.IsolatedAsyncioTestCase):
    """가짜 HA(WebSocket) + 가짜 월패드 앱으로 main.App 전체 흐름."""

    async def test_flow(self):
        from aiohttp import web

        calls = []
        ws_holder = {}

        async def ha_ws(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            ws_holder["ws"] = ws
            await ws.send_json({"type": "auth_required"})
            await ws.receive_json()
            await ws.send_json({"type": "auth_ok"})
            async for frame in ws:
                msg = frame.json()
                t, i = msg["type"], msg["id"]
                if t == "subscribe_events":
                    await ws.send_json({"id": i, "type": "result", "success": True, "result": None})
                elif t == "get_states":
                    states = [
                        {"entity_id": "weather.home", **st("sunny", {"temperature": 2.4})},
                        {"entity_id": "sensor.ev_floor", **st("5")},
                        {"entity_id": "sensor.ev_dir", **st("up")},
                        {"entity_id": "sensor.unrelated", **st("x")},
                    ]
                    await ws.send_json({"id": i, "type": "result", "success": True, "result": states})
                elif t == "call_service":
                    calls.append((msg["domain"], msg["service"], (msg.get("target") or {}).get("entity_id")))
                    res = {"context": {}}
                    if msg.get("return_response"):
                        res["response"] = {"weather.home": {"forecast": [
                            {"datetime": "2026-11-30T03:00:00+00:00", "temperature": 6, "templow": -2}]}}
                    await ws.send_json({"id": i, "type": "result", "success": True, "result": res})
            return ws

        web_app = web.Application()
        web_app.router.add_get("/ws", ha_ws)
        runner = web.AppRunner(web_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        ha_port = site._server.sockets[0].getsockname()[1]

        app_rx = asyncio.Queue()
        app_writer = {}

        async def wallpad_app(reader, writer):
            await reader.readline()  # hello
            app_writer["w"] = writer
            writer.write(b'{"t":"hello","ver":1,"visible":false}\n')
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    return
                await app_rx.put(json.loads(line))

        server = await asyncio.start_server(wallpad_app, "127.0.0.1", 0)
        app_port = server.sockets[0].getsockname()[1]

        os.environ["HA_WS_URL"] = f"http://127.0.0.1:{ha_port}/ws"
        os.environ["HA_TOKEN"] = "x"
        import tempfile

        tmp = tempfile.mkdtemp()
        os.environ["SCREEN_DATA"] = tmp
        from screen import main as m
        m.DATA = tmp
        o = {**OPTS, "mango_host": "h", "mango_user": "root", "home_activity": "a.b/c.D",
             "ev_call_script": "script.call", "ev_watch_timer": "timer.watch",
             "ev_call_status_entity": "", "ev_phase_entity": "", "ev_tracking_timer": "",
             "ev_home_floor_entity": "", "meter_prefix": ""}
        app = m.App(o)
        fake = FakeMango(app_port)
        app.link.mango = fake

        async def nop(*_a):
            return None
        app.prepare = nop
        app.mango.ensure_key = lambda: asyncio.sleep(0, "ssh-ed25519 AAA test")
        runner_task = asyncio.create_task(app.run())

        async def next_msg(kind):
            while True:
                msg = await asyncio.wait_for(app_rx.get(), 5)
                if msg["t"] == kind:
                    return msg

        try:
            snap = await next_msg("snap")
            # HA 연결 전에 앱이 먼저 붙었을 수 있으니 ev 는 snap 또는 이어지는 patch 로 확인
            ev = snap["data"]["ev"]
            while ev["floor"] != "5":
                ev = (await next_msg("patch"))["data"].get("ev", ev)
            self.assertEqual((ev["floor"], ev["dir"]), ("5", "up"))

            # HA 상태 변화 → patch
            await ws_holder["ws"].send_json({"type": "event", "event": {"event_type": "state_changed", "data": {
                "entity_id": "sensor.ev_floor", "new_state": {"entity_id": "sensor.ev_floor", **st("6")}}}})
            while True:
                p = await next_msg("patch")
                if p["data"].get("ev", {}).get("floor") == "6":
                    break

            # 화면 보임 → timer.start, 호출 → script.turn_on + ack, 숨김 → timer.cancel
            w = app_writer["w"]
            w.write(b'{"t":"visible","on":true}\n{"t":"cmd","id":7,"do":"ev_call"}\n')
            await w.drain()
            ack = await next_msg("ack")
            self.assertEqual((ack["id"], ack["ok"]), (7, True))
            w.write(b'{"t":"visible","on":false}\n')
            await w.drain()
            for _ in range(50):
                if ("timer", "cancel", "timer.watch") in calls:
                    break
                await asyncio.sleep(0.05)
            self.assertIn(("timer", "start", "timer.watch"), calls)
            self.assertIn(("script", "turn_on", "script.call"), calls)
            self.assertIn(("timer", "cancel", "timer.watch"), calls)
            self.assertIn(("weather", "get_forecasts", "weather.home"), calls)
        finally:
            runner_task.cancel()
            await app.link._close_tunnel()
            server.close()
            await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
