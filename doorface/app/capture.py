"""도어카메라 프레임 캡처: 애드온 → SSH(망고) → adb → 월패드 cmxmm videoCapture.

한 SSH 세션 안에서 #201(세대현관 모니터링) 호출 후 프레임을 연속으로 캡처해
base64 텍스트로 흘려보내고, 여기서 한 장씩 디코딩해 넘긴다.
"""
from __future__ import annotations

import asyncio
import base64
import glob
import logging
import os
import time
from typing import AsyncIterator, Callable

log = logging.getLogger("doorface.capture")

CMXMM_PORT = 29720
REMOTE_FILE = "/tmp/doorface.jpg"


def soap_request_b64(w=720, h=480, path=REMOTE_FILE) -> str:
    body = (
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:ns1="urn:cmm"><SOAP-ENV:Body><ns1:videoCapture>'
        f"<capw>{w}</capw><caph>{h}</caph><file>{path}</file>"
        "</ns1:videoCapture></SOAP-ENV:Body></SOAP-ENV:Envelope>"
    )
    req = (
        "POST / HTTP/1.1\r\nContent-Type: text/xml\r\n"
        f"Content-Length: {len(body.encode())}\r\nConnection: close\r\n\r\n{body}"
    )
    return base64.b64encode(req.encode()).decode()


def soap_getref_b64() -> str:
    """cmxmm getRef: 사용 중인 영상·음성 세션 수 (통화 중이면 1 이상, 없으면 0)."""
    body = ('<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:ns1="urn:cmm"><SOAP-ENV:Body><ns1:getRef></ns1:getRef></SOAP-ENV:Body></SOAP-ENV:Envelope>')
    req = ("POST / HTTP/1.1\r\nContent-Type: text/xml\r\n"
           f"Content-Length: {len(body.encode())}\r\nConnection: close\r\n\r\n{body}")
    return base64.b64encode(req.encode()).decode()


def hangup_script() -> str:
    """#201 모니터링 통화 끊기.
    월패드 '통화' 버튼 신호(ledaction.CONV)는 모니터링 중엔 1번째=응답(양방향 음성), 2번째=끊기.
    통화가 없을 때 보내면 통화 화면을 새로 띄우므로, getRef로 통화 중일 때만 보냄."""
    conv = "adb shell 'am broadcast -a com.commax.service.system.ledaction.CONV' </dev/null >/dev/null 2>&1"
    return "\n".join([
        f"G='{soap_getref_b64()}'",
        "ref(){ adb shell 'echo '\"$G\"' | busybox base64 -d | busybox nc -w 3 127.0.0.1 %d' </dev/null "
        "| tr -d '\\r' | sed -n 's/.*<out>\\([0-9]*\\)<.*/\\1/p'; }" % CMXMM_PORT,
        'r=$(ref); echo "@@REF0 ${r:-?}"',
        '[ -n "$r" ] || { echo "@@DONE unknown"; exit 0; }',
        '[ "$r" -gt 0 ] || { echo "@@DONE none"; exit 0; }',
        f"{conv}; sleep 1; {conv}; sleep 1",
        'r=$(ref); echo "@@REF1 ${r:-?}"',
        'if [ -n "$r" ] && [ "$r" -gt 0 ]; then',
        f"  {conv}; sleep 1; r=$(ref); echo \"@@REF2 ${{r:-?}}\"",
        "fi",
        'if [ -n "$r" ] && [ "$r" -eq 0 ]; then echo "@@DONE ended"; else echo "@@DONE fail"; fi',
    ]) + "\n"


def remote_header(warmup: int, call: bool) -> str:
    """망고 셸에 먼저 보내는 부분: 통화 걸기 + 프레임 1장 찍는 함수 cap 정의.
    이후 애드온이 'cap N' 줄을 하나씩 보내 프레임을 요청함 — 요청 간격을 애드온이 조절할 수 있음."""
    req = soap_request_b64()
    lines = [f"REQ='{req}'"]
    if call:
        # 통화 걸기는 백그라운드로: 끝날 때까지(수 초) 기다리지 않고 바로 프레임 요청을 시작함.
        # 영상이 준비되기 전 요청은 빈 프레임으로 돌아오고, 준비되는 즉시 첫 사진을 받음.
        # 걸린 시간은 stderr로 남김(@@B 시작 끝, /proc/uptime 기준) — 프레임 출력(stdout)과 섞이지 않게
        lines.append(
            "( read a _ </proc/uptime; adb shell 'am broadcast -a com.commax.sipua.NEW_OUTGOING_CALL "
            "--es android.intent.extra.PHONE_NUMBER \"#201\"' </dev/null >/dev/null 2>&1; "
            "read b _ </proc/uptime; echo \"@@B $a $b\" >&2 ) &")
        if int(warmup) > 0:
            lines.append(f"sleep {int(warmup)}")
    # 월패드 쪽 명령은 작은따옴표로 감싸 망고 셸이 $를 풀지 않게 하고, $REQ만 망고에서 끼워 넣음.
    # cmxmm이 파일을 다 쓸 때까지(크기가 멈출 때까지) 기다린 뒤 base64로 내보냄 — 덜 써진 JPEG 방지.
    f = REMOTE_FILE
    wall = (
        "busybox base64 -d | busybox nc -w 3 127.0.0.1 %d >/dev/null; "
        "read u1 _ </proc/uptime; "
        "k=0; while [ $k -lt 15 ]; do a=$(busybox stat -c %%s %s 2>/dev/null); "
        "busybox usleep 40000 2>/dev/null; b=$(busybox stat -c %%s %s 2>/dev/null); "
        '[ -n "$a" ] && [ "$a" = "$b" ] && [ "$a" -gt 0 ] && break; k=$((k+1)); done; '
        "read u2 _ </proc/uptime; busybox base64 %s 2>/dev/null; read u3 _ </proc/uptime; busybox rm -f %s; "
        # 단계별 시간(월패드 /proc/uptime): 시작, 촬영 끝, 파일 확인 끝, 전송 끝
        'echo "@@T $u0 $u1 $u2 $u3"'
    ) % (CMXMM_PORT, f, f, f, f)
    lines += [
        "cap() {",
        '  echo "@@F $1"',
        # </dev/null: 망고 셸의 입력(애드온이 보내는 다음 명령)을 adb가 읽어 가지 않게 함.
        # 안 막으면 adb가 입력이 끝나길 기다리느라 프레임마다 3~4초씩 늦어짐
        "  adb shell 'read u0 _ </proc/uptime; echo '\"$REQ\"' | " + wall + "' </dev/null",
        '  echo "@@E $1"',
        "}",
        'echo "@@READY"',
    ]
    return "\n".join(lines) + "\n"


class Capturer:
    def __init__(self, data_dir: str, settings):
        self.ssh_dir = os.path.join(data_dir, "ssh")
        self.key = os.path.join(self.ssh_dir, "id_ed25519")
        self.settings = settings
        self.mock_dir = os.environ.get("DOORFACE_MOCK_DIR")
        # 미리 열어 둔 SSH 연결: (프로세스, 접속 정보, 만든 시각). 스캔 시작 때 접속 시간(0.6~3초)을 없앰
        self._standby = None
        self._kick: asyncio.Event | None = None
        self._standby_task = None

    # ---------- SSH 키 ----------
    async def ensure_key(self):
        os.makedirs(self.ssh_dir, exist_ok=True)
        if not os.path.exists(self.key):
            try:
                p = await asyncio.create_subprocess_exec(
                    "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "doorface-addon", "-f", self.key)
                await p.wait()
            except FileNotFoundError:
                log.error("ssh-keygen 없음 — openssh-client 필요")

    def public_key(self) -> str:
        try:
            with open(self.key + ".pub") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _ssh_cmd(self) -> list[str]:
        m = self.settings.get()["mango"]
        return [
            "ssh", "-i", self.key, "-p", str(m["port"]),
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={os.path.join(self.ssh_dir, 'known_hosts')}",
            "-o", "ServerAliveInterval=5",
            f"{m['user']}@{m['host']}", "sh", "-s",
        ]

    # ---------- 미리 열어 둔 SSH 연결 ----------
    STANDBY_MAX_AGE = 240     # 이보다 오래된 대기 연결은 새로 바꿈(초)

    async def _spawn(self):
        """망고에 접속해 셸이 준비될 때까지 기다린 프로세스를 돌려줌."""
        p = await asyncio.create_subprocess_exec(
            *self._ssh_cmd(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024)
        try:
            p.stdin.write(b"echo @@UP\n")
            await p.stdin.drain()
            line = await asyncio.wait_for(p.stdout.readline(), 10)
            if line.strip() != b"@@UP":
                raise RuntimeError("망고 셸 응답 없음")
        except Exception:
            self._discard(p)
            raise
        return p

    @staticmethod
    def _discard(p):
        if p is not None and p.returncode is None:
            try:
                p.kill()
            except ProcessLookupError:
                pass
        if p is not None:
            asyncio.create_task(p.wait())

    async def _take(self):
        """대기 연결이 쓸 만하면 넘겨주고, 아니면 새로 접속. (프로세스, 대기 연결 사용 여부)"""
        sb, self._standby = self._standby, None
        if self._kick:
            self._kick.set()      # 다음 스캔용 대기 연결을 다시 만들도록
        key = tuple(self._ssh_cmd())
        if sb and sb[0].returncode is None and sb[1] == key and time.time() - sb[2] < self.STANDBY_MAX_AGE:
            return sb[0], True
        if sb:
            self._discard(sb[0])
        return await self._spawn(), False

    def start_standby(self):
        if self.mock_dir or self._standby_task:
            return
        self._kick = asyncio.Event()
        self._standby_task = asyncio.create_task(self._standby_loop())

    async def _standby_loop(self):
        fail = 0
        while True:
            try:
                sb = self._standby
                stale = sb and (sb[0].returncode is not None or sb[1] != tuple(self._ssh_cmd())
                                or time.time() - sb[2] >= self.STANDBY_MAX_AGE)
                if stale:
                    self._standby = None
                    self._discard(sb[0])
                if self._standby is None and self.settings.get()["mango"]["host"] and os.path.exists(self.key):
                    key = tuple(self._ssh_cmd())
                    p = await self._spawn()
                    if self._standby is None:
                        self._standby = (p, key, time.time())
                    else:
                        self._discard(p)
                    fail = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                fail += 1
                if fail in (1, 10) or fail % 60 == 0:
                    log.warning("대기 SSH 연결 실패(%d회): %s", fail, e)
            self._kick.clear()
            try:
                await asyncio.wait_for(self._kick.wait(), 20 if fail == 0 else min(60, 5 * fail))
            except asyncio.TimeoutError:
                pass

    async def test(self) -> dict:
        if self.mock_dir:
            return {"ok": True, "detail": "mock mode"}
        if not self.settings.get()["mango"]["host"]:
            return {"ok": False, "detail": "망고 주소가 비어 있음"}
        p = await asyncio.create_subprocess_exec(
            *self._ssh_cmd(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(
                p.communicate(b"adb devices; adb shell 'busybox pidof cmxmm'\n"), 20)
        except asyncio.TimeoutError:
            p.kill()
            return {"ok": False, "detail": "시간 초과"}
        text = out.decode(errors="replace").replace("\r", "")
        ok = p.returncode == 0 and "\tdevice" in text
        return {"ok": ok, "detail": text.strip()[-800:]}

    # ---------- 프레임 스트림 ----------
    async def frames(self, n: int, warmup: int, call: bool = True,
                     pace: Callable[[], float] | None = None) -> AsyncIterator[dict]:
        """{"jpg": bytes|None, "status": ok|empty|partial, "cap": 캡처 소요(s), "at": 시작 후 도착(s)}
        pace(): 다음 프레임을 요청하기 전에 쉴 시간(초). 얼굴이 안 보일 땐 천천히 찍는 데 씀."""
        if self.mock_dir:
            async for b in self._mock(n, warmup, pace):
                yield b
            return
        t0 = time.time()
        p, warm = await self._take()
        ready_at = round(time.time() - t0, 2)

        async def send(text: str):
            p.stdin.write(text.encode())
            await p.stdin.drain()

        buf: list[str] | None = None
        first_ok = None
        wp = None
        stages: list[dict] = []    # 정상 프레임의 단계별 시간
        lag: list[float] = []
        treq = time.time()
        tf = t0
        i = 0
        try:
            await send(remote_header(warmup, call))
            treq = time.time()
            await send("cap 0\n")
            while True:
                line = await asyncio.wait_for(p.stdout.readline(), warmup + 20)
                if not line:
                    break
                s = line.decode(errors="replace").strip()
                if s == "@@READY":
                    continue
                if s.startswith("@@T "):
                    try:
                        u = [float(x) for x in s.split()[1:5]]
                        wp = {"shot": u[1] - u[0], "wait": u[2] - u[1], "send": u[3] - u[2]}
                    except (ValueError, IndexError):
                        wp = None
                    continue
                if s.startswith("@@F"):
                    buf = []
                    tf = time.time()
                    lag.append(tf - treq)    # 요청을 보낸 뒤 망고 셸이 실행을 시작하기까지
                    wp = None
                elif s.startswith("@@E"):
                    data = b""
                    try:
                        data = base64.b64decode("".join(buf or []), validate=False)
                    except Exception:  # noqa: BLE001
                        pass
                    buf = None
                    now = time.time()
                    info = {"cap": round(now - tf, 2), "at": round(now - t0, 2)}
                    if wp and data[:2] == b"\xff\xd8":
                        # 연결·기타 = 망고에서 잰 한 장 시간 - 월패드 안에서 쓴 시간 (adb 접속, 망고→애드온 전달 등)
                        stages.append({**wp, "other": (now - tf) - sum(wp.values())})
                    if data[:2] != b"\xff\xd8":
                        yield {**info, "jpg": None, "status": "empty"}
                    elif data[-2:] != b"\xff\xd9":
                        yield {**info, "jpg": None, "status": "partial"}
                    else:
                        if first_ok is None:
                            first_ok = info["at"]
                            log.info("준비 시간: SSH %.2f초(%s), 첫 사진 %.2f초 (빈 응답 %d번)",
                                     ready_at, "미리 연결" if warm else "새 연결", first_ok, i)
                        yield {**info, "jpg": data, "status": "ok"}
                    i += 1
                    if i >= n:
                        break
                    # 영상이 아직 안 나오는 동안은 바로 다시 요청, 나온 뒤엔 pace만큼 쉼
                    if data[:2] != b"\xff\xd8":
                        await asyncio.sleep(0.2)   # 영상 준비 전: 월패드에 요청이 몰리지 않게 살짝 쉼
                    elif pace:
                        # 쉬는 동안에도 0.1초마다 다시 확인 — 방금 프레임에서 얼굴이 잡히면 바로 다음 프레임 요청
                        d, waited = pace(), 0.0
                        while waited < d and pace() > 0:
                            await asyncio.sleep(0.1)
                            waited += 0.1
                    treq = time.time()
                    await send(f"cap {i}\n")
                elif buf is not None and s:
                    buf.append(s)
        finally:
            try:
                p.stdin.write(b"exit\n")
                p.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            if p.returncode is None:
                try:
                    await asyncio.wait_for(p.wait(), 3)
                except asyncio.TimeoutError:
                    p.kill()
            err = b""
            try:
                err = await asyncio.wait_for(p.stderr.read(), 2)
            except Exception:  # noqa: BLE001
                pass
            await p.wait()
            if stages:
                # 첫 장은 영상 준비 대기가 섞이므로 둘째 장부터 평균 (한 장뿐이면 그 장)
                use = stages[1:] or stages
                avg = {k: sum(x[k] for x in use) / len(use) for k in use[0]}
                log.info("사진 단계별 평균(%d장): 촬영 %.2f초, 파일 확인 %.2f초, 전송 %.2f초, 연결·기타 %.2f초, 요청 지연 %.2f초",
                         len(use), avg["shot"], avg["wait"], avg["send"], avg["other"],
                         sum(lag[1:] or lag) / max(len(lag[1:] or lag), 1))
            txt = err.decode(errors="replace")
            for ln in txt.splitlines():
                if ln.startswith("@@B "):
                    try:
                        _, a, b = ln.split()
                        log.info("통화 걸기(am broadcast) %.2f초", float(b) - float(a))
                    except ValueError:
                        pass
            rest = "\n".join(ln for ln in txt.splitlines() if not ln.startswith("@@B ")).strip()
            if rest:
                log.info("ssh: %s", rest[-300:])

    async def hangup(self) -> str:
        """통화 중이면 끊음. 반환: ended / none(통화 없음) / fail / unknown / error"""
        if self.mock_dir:
            return "none"
        try:
            p = await asyncio.create_subprocess_exec(
                *self._ssh_cmd(), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(p.communicate(hangup_script().encode()), 30)
        except Exception as e:  # noqa: BLE001
            log.warning("통화 끊기 실패: %s", e)
            return "error"
        text = out.decode(errors="replace")
        status = next((ln.split()[1] for ln in text.splitlines() if ln.startswith("@@DONE")), "error")
        refs = " ".join(ln.strip() for ln in text.splitlines() if ln.startswith("@@REF"))
        log.info("통화 끊기: %s (%s)", status, refs)
        return status

    async def _mock(self, n, warmup, pace=None):
        files = sorted(glob.glob(os.path.join(self.mock_dir, "*.jp*g")))
        t0 = time.time()
        await asyncio.sleep(min(warmup, 1))
        for i in range(n):
            if not files:
                return
            await asyncio.sleep(0.35 + (pace() if pace and i else 0))
            with open(files[i % len(files)], "rb") as f:
                yield {"jpg": f.read(), "status": "ok", "cap": 0.35, "at": round(time.time() - t0, 2)}
