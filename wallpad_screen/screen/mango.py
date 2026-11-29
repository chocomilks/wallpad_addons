"""망고(OpenWrt, adb 호스트)를 거쳐 월패드를 다루는 부분.

원칙: 망고는 단순 통로 — 상주 데몬·파일을 남기지 않는다. 모든 접속은 이 애드온이 SSH 로 시작한다.
  - 앱 버전 확인 / 설치(업데이트) / 서비스 시작: 짧은 SSH 명령
  - 앱 연결: SSH -L 터널 + 그 세션 안에서 adb forward (세션이 끊기면 터널도 사라짐)
APK 설치 때만 망고 /tmp(RAM)에 APK 를 잠깐 두고 adb push 직후 지운다.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re

log = logging.getLogger("wallpad_screen.mango")

PKG = "io.github.chocomilks.wallpadscreen"
SERVICE = f"{PKG}/.ScreenService"
_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9._]+/[A-Za-z0-9._$]+$")


def check_options(o: dict) -> list[str]:
    bad = [k for k in ("mango_host", "mango_user") if not _SAFE.match(str(o.get(k, "")))]
    if not _SAFE_COMPONENT.match(str(o.get("home_activity", ""))):
        bad.append("home_activity")
    return bad


class Mango:
    def __init__(self, o: dict, data_dir: str):
        self.o = o
        self.port = int(o.get("link_port", 18765))
        self.ssh_dir = os.path.join(data_dir, "ssh")
        self.key = os.path.join(self.ssh_dir, "id_ed25519")

    async def ensure_key(self) -> str:
        os.makedirs(self.ssh_dir, exist_ok=True)
        if not os.path.exists(self.key):
            p = await asyncio.create_subprocess_exec(
                "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "wallpad-screen-addon", "-f", self.key)
            await p.wait()
        try:
            with open(self.key + ".pub") as f:
                return f.read().strip()
        except OSError:
            return ""

    def ssh_base(self) -> list[str]:
        o = self.o
        return ["ssh", "-i", self.key, "-p", str(o.get("mango_port", 22)),
                "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                "-o", f"UserKnownHostsFile={os.path.join(self.ssh_dir, 'known_hosts')}",
                "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3"]

    def _target(self) -> str:
        return f"{self.o['mango_user']}@{self.o['mango_host']}"

    async def run(self, remote: str, stdin: bytes | None = None, timeout: float = 60) -> str:
        """망고에서 명령 하나 실행 → stdout (실패하면 RuntimeError)."""
        p = await asyncio.create_subprocess_exec(
            *self.ssh_base(), self._target(), remote,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(p.communicate(stdin), timeout)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
            raise RuntimeError(f"망고 SSH 시간 초과({int(timeout)}초)")
        if p.returncode != 0:
            msg = err.decode(errors="replace").strip()[-300:] or f"종료코드 {p.returncode}"
            raise RuntimeError(f"망고 SSH 실패: {msg}")
        return out.decode("utf-8", errors="replace").replace("\r", "")

    # ---------- 앱 설치·시작 ----------

    async def app_version(self) -> int:
        out = await self.run(f"adb shell dumpsys package {PKG} </dev/null | grep -m1 versionCode || true")
        m = re.search(r"versionCode=(\d+)", out)
        return int(m.group(1)) if m else 0

    async def install(self, apk: bytes) -> None:
        # stdin 으로 APK 를 받아 망고 /tmp(RAM)에 잠깐 두고 push → pm install → 양쪽 모두 바로 삭제
        remote = (
            'f=/tmp/wallpad-screen.$$.apk; trap \'rm -f "$f"\' EXIT; '
            'cat > "$f" && adb push "$f" /data/local/tmp/wallpad-screen.apk >/dev/null 2>&1 </dev/null && '
            "adb shell 'pm install -r /data/local/tmp/wallpad-screen.apk; "
            "rm -f /data/local/tmp/wallpad-screen.apk' </dev/null"
        )
        out = await self.run(remote, stdin=apk, timeout=120)
        if "Success" in out:
            return
        if "INCONSISTENT_CERTIFICATES" in out or "UPDATE_INCOMPATIBLE" in out:
            log.warning("서명이 달라 기존 앱을 지우고 다시 설치합니다")
            await self.run(f"adb shell pm uninstall {PKG} </dev/null")
            out = await self.run(remote, stdin=apk, timeout=120)
            if "Success" in out:
                return
        raise RuntimeError(f"앱 설치 실패: {out.strip()[-200:]}")

    async def start_service(self, token: str) -> None:
        home = self.o["home_activity"]
        await self.run(f"adb shell 'am startservice -n {SERVICE} --es token {token} --es home {home}' </dev/null")

    # ---------- 연결 터널 ----------

    async def open_tunnel(self) -> asyncio.subprocess.Process:
        """애드온 127.0.0.1:port → 망고 127.0.0.1:port → (adb forward) → 월패드 127.0.0.1:port."""
        p = self.port
        return await asyncio.create_subprocess_exec(
            *self.ssh_base(), "-o", "ExitOnForwardFailure=yes",
            "-L", f"127.0.0.1:{p}:127.0.0.1:{p}", self._target(),
            f"adb forward tcp:{p} tcp:{p} && echo FORWARD_OK && while :; do sleep 3600; done",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
