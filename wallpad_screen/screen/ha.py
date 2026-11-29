"""Home Assistant WebSocket 클라이언트 (Supervisor 프록시 경유).

- 시작 시 get_states 로 지켜볼 엔티티 상태를 한 번 받고, 이후 state_changed 이벤트로 갱신
- call_service(..., return_response) 로 서비스 호출 (날씨 예보 조회, 스크립트 실행, 타이머)
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import os
from typing import Callable

import aiohttp

log = logging.getLogger("wallpad_screen.ha")


class HA:
    def __init__(self, watched: list[str], on_change: Callable[[str | None], None]):
        self.url = os.environ.get("HA_WS_URL", "ws://supervisor/core/websocket")
        self.token = os.environ.get("HA_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", "")
        self.watched = set(watched)
        self.on_change = on_change  # 엔티티 id (전체 새로고침이면 None)
        self.states: dict[str, dict] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self.ready = asyncio.Event()

    async def run(self):
        delay = 2
        while True:
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.ws_connect(self.url, heartbeat=30, max_msg_size=0) as ws:
                        await self._session(ws)
                delay = 2
            except Exception as e:  # noqa: BLE001
                log.warning("HA 연결 끊김: %s (%d초 뒤 재시도)", e, delay)
            self.ready.clear()
            self._ws = None
            for f in self._pending.values():
                if not f.done():
                    f.set_exception(ConnectionError("HA 연결 끊김"))
            self._pending.clear()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def _session(self, ws):
        msg = await ws.receive_json()
        if msg.get("type") != "auth_required":
            raise RuntimeError(f"예상 못한 첫 메시지: {msg}")
        await ws.send_json({"type": "auth", "access_token": self.token})
        msg = await ws.receive_json()
        if msg.get("type") != "auth_ok":
            raise RuntimeError(f"HA 인증 실패: {msg.get('message')}")
        self._ws = ws
        reader = asyncio.create_task(self._reader(ws))
        try:
            await self._request({"type": "subscribe_events", "event_type": "state_changed"})
            states = await self._request({"type": "get_states"})
            self.states = {s["entity_id"]: s for s in states if s["entity_id"] in self.watched}
            missing = sorted(self.watched - set(self.states))
            if missing:
                log.warning("HA 에 없는 엔티티(설정 확인): %s", ", ".join(missing))
            log.info("HA 연결됨 (엔티티 %d개 구독)", len(self.states))
            self.ready.set()
            self.on_change(None)
            await reader
        finally:
            reader.cancel()

    async def _reader(self, ws):
        async for m in ws:
            if m.type != aiohttp.WSMsgType.TEXT:
                if m.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                continue
            msg = m.json()
            t = msg.get("type")
            if t == "event":
                ev = msg.get("event", {})
                if ev.get("event_type") != "state_changed":
                    continue
                d = ev.get("data", {})
                eid = d.get("entity_id")
                if eid in self.watched:
                    if d.get("new_state"):
                        self.states[eid] = d["new_state"]
                    else:
                        self.states.pop(eid, None)
                    self.on_change(eid)
            elif t == "result":
                f = self._pending.pop(msg.get("id"), None)
                if f and not f.done():
                    if msg.get("success"):
                        f.set_result(msg.get("result"))
                    else:
                        err = msg.get("error") or {}
                        f.set_exception(RuntimeError(err.get("message") or str(err)))

    async def _request(self, payload: dict, timeout: float = 20):
        if self._ws is None:
            raise ConnectionError("HA 연결 안 됨")
        i = next(self._ids)
        f = asyncio.get_running_loop().create_future()
        self._pending[i] = f
        await self._ws.send_json({**payload, "id": i})
        return await asyncio.wait_for(f, timeout)

    async def call(self, domain: str, service: str, data: dict | None = None,
                   target: dict | None = None, response: bool = False):
        p = {"type": "call_service", "domain": domain, "service": service, "service_data": data or {}}
        if target:
            p["target"] = target
        if response:
            p["return_response"] = True
        r = await self._request(p)
        return (r or {}).get("response") if response else r
