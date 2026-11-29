"""월패드 앱과의 연결 (SSH 터널 위의 TCP, 한 줄에 JSON 하나).

애드온이 클라이언트: hello{token} → 앱이 hello{ver,visible} 로 답하면 연결 성립.
연결되면 on_connect 로 전체 상태(snap)를 보내고, 10초마다 ping. 앱이 보내는 visible/cmd 는 on_message 로.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

from .mango import Mango

log = logging.getLogger("wallpad_screen.link")

PING_S = 10
READ_TIMEOUT_S = 35


class AppLink:
    def __init__(self, mango: Mango, token: str,
                 on_connect: Callable[[dict], Awaitable[None]],
                 on_message: Callable[[dict], Awaitable[None]],
                 on_disconnect: Callable[[], Awaitable[None]],
                 recover: Callable[[], Awaitable[None]]):
        self.mango = mango
        self.token = token
        self.on_connect = on_connect
        self.on_message = on_message
        self.on_disconnect = on_disconnect
        self.recover = recover  # 연속 실패 시 앱 서비스 재시작 등
        self.connected = False
        self._writer: asyncio.StreamWriter | None = None
        self._tunnel: asyncio.subprocess.Process | None = None

    async def send(self, msg: dict) -> bool:
        w = self._writer
        if w is None:
            return False
        try:
            w.write((json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
            await w.drain()
            return True
        except (ConnectionError, OSError) as e:
            log.info("전송 실패: %s", e)
            return False

    async def run(self):
        fails = 0
        while True:
            try:
                await self._ensure_tunnel()
                await self._session()
                fails = 0
            except Exception as e:  # noqa: BLE001
                # 연결이 성립했다가 끊긴 건 새로 세기 시작 (연속으로 붙지 못할 때만 복구 단계로)
                fails = 1 if self.connected else fails + 1
                log.log(logging.INFO if fails < 3 else logging.WARNING, "앱 연결 끊김/실패(%d): %s", fails, e)
            if self.connected:
                self.connected = False
                await self.on_disconnect()
            self._writer = None
            if fails and fails % 3 == 0:
                await self._close_tunnel()
                try:
                    await self.recover()
                except Exception as e:  # noqa: BLE001
                    log.warning("앱 복구 실패: %s", e)
            await asyncio.sleep(min(2 * max(fails, 1), 30))

    async def _ensure_tunnel(self):
        if self._tunnel and self._tunnel.returncode is None:
            return
        self._tunnel = await self.mango.open_tunnel()
        try:
            line = await asyncio.wait_for(self._tunnel.stdout.readline(), 15)
        except asyncio.TimeoutError:
            line = b""
        if b"FORWARD_OK" not in line:
            err = b""
            if self._tunnel.returncode is not None or not line:
                await self._close_tunnel()
                err = await self._drain_err()
            raise RuntimeError("터널/adb forward 실패: " + (err.decode(errors="replace").strip()[-200:] or "응답 없음"))
        log.info("터널 열림 (망고 adb forward tcp:%d)", self.mango.port)

    async def _drain_err(self) -> bytes:
        t = self._tunnel
        if t is None or t.stderr is None:
            return b""
        try:
            return await asyncio.wait_for(t.stderr.read(), 2)
        except asyncio.TimeoutError:
            return b""

    async def _close_tunnel(self):
        t, self._tunnel = self._tunnel, None
        if t and t.returncode is None:
            t.terminate()
            try:
                await asyncio.wait_for(t.wait(), 5)
            except asyncio.TimeoutError:
                t.kill()

    async def _session(self):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", self.mango.port), 10)
        try:
            self._writer = writer
            await self.send({"t": "hello", "token": self.token})
            raw = await asyncio.wait_for(reader.readline(), 8)
            if not raw:
                raise ConnectionError("앱이 연결을 닫음 (토큰 불일치이거나 앱 서비스가 안 떠 있음)")
            hello = json.loads(raw)
            if hello.get("t") != "hello":
                raise ConnectionError(f"예상 못한 응답: {hello}")
            self.connected = True
            log.info("월패드 앱 연결됨 (앱 버전 %s)", hello.get("ver"))
            await self.on_connect(hello)
            pinger = asyncio.create_task(self._pinger())
            try:
                while True:
                    raw = await asyncio.wait_for(reader.readline(), READ_TIMEOUT_S)
                    if not raw:
                        raise ConnectionError("앱이 연결을 닫음")
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if msg.get("t") != "pong":
                        await self.on_message(msg)
            finally:
                pinger.cancel()
        finally:
            self._writer = None
            writer.close()

    async def _pinger(self):
        while True:
            await asyncio.sleep(PING_S)
            await self.send({"t": "ping"})
