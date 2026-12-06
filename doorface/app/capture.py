"""도어카메라 프레임 캡처: 애드온 → SSH(망고) → adb → 월패드 cmxmm videoCapture.

한 SSH 세션 안에서 #201(세대현관 모니터링) 호출 후 프레임을 연속으로 캡처해
base64 텍스트로 흘려보내고, 여기서 한 장씩 디코딩해 넘긴다.
"""
from __future__ import annotations

import asyncio
import re
import base64
import glob
import logging
import os
import time
from typing import AsyncIterator, Callable

import cv2
import numpy as np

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


DOOROPEN_EVENT = 33   # 월패드 문열림 버튼 = cmxmm reqCheckEvent(nCheckValue=33). 통화 없이도 세대현관이 열림(화면 안 켜짐)


def soap_dooropen_b64() -> str:
    body = ('<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:ns1="urn:cmm"><SOAP-ENV:Body><ns1:reqCheckEvent>'
            f"<nCheckValue>{DOOROPEN_EVENT}</nCheckValue><chDummy></chDummy>"
            "</ns1:reqCheckEvent></SOAP-ENV:Body></SOAP-ENV:Envelope>")
    req = ("POST / HTTP/1.1\r\nContent-Type: text/xml\r\n"
           f"Content-Length: {len(body.encode())}\r\nConnection: close\r\n\r\n{body}")
    return base64.b64encode(req.encode()).decode()


def dooropen_script(times=(0.0,)) -> str:
    """월패드 cmxmm에 문열림 이벤트를 times(초, 첫 전송 기준) 시각마다 보내고 응답을 @@OPEN 줄로 돌려줌.
    한 번의 adb shell 안에서 busybox usleep으로 간격을 맞춤 → 0/0.3/0.8초처럼 촘촘하게 보낼 수 있음.
    응답마다 @@S 로 구분."""
    ts = sorted(max(0.0, float(t)) for t in times) or [0.0]
    parts, prev = [], ts[0]
    for i, t in enumerate(ts):
        if i:
            parts.append("busybox usleep %d" % int((t - prev) * 1e6))
        parts.append("s")
        prev = t
    return ("adb shell 'R=%s; s(){ echo $R | busybox base64 -d | busybox nc -w 3 127.0.0.1 %d; echo @@S; }; %s' </dev/null "
            "| tr -d '\\r' | tr '\\n' ' ' | sed 's/^/@@OPEN /'; echo\n"
            % (soap_dooropen_b64(), CMXMM_PORT, "; ".join(parts)))


def hangup_script(late: bool = False) -> str:
    """#201 모니터링 통화 끊기.
    월패드 '통화' 버튼 신호(ledaction.CONV)는 모니터링 중엔 1번째=응답(양방향 음성), 2번째=끊기.
    통화가 없을 때 보내면 번호 누르는 화면(통화 화면)을 새로 띄우므로, 매번 getRef로 통화 중일 때만 보냄.
    월패드는 #201 통화를 약 25~30초에 스스로 끊음 — 그 순간과 겹치면 신호가 통화 끝난 뒤에 도착해 번호 화면이 뜸:
      - late(통화 시작 후 23초 넘음): 아예 보내지 않고 월패드가 스스로 끊게 둠
      - 1번째 신호 뒤 통화가 이미 끝났으면 2번째는 보내지 않음
      - 끝에 화면 포커스를 확인해 번호 화면(Dial)이 떠 있으면 뒤로 가기로 닫음"""
    conv = "adb shell 'am broadcast -a com.commax.service.system.ledaction.CONV' </dev/null >/dev/null 2>&1"
    focus = ("fix(){ f=$(adb shell 'dumpsys window windows | busybox grep -m1 mCurrentFocus' </dev/null | tr -d '\\r'); "
             'echo "@@FOCUS $f"; case "$f" in *[Dd]ial*) adb shell input keyevent 4 </dev/null; echo "@@FIX back";; esac; }')
    lines = [
        f"G='{soap_getref_b64()}'",
        "ref(){ adb shell 'echo '\"$G\"' | busybox base64 -d | busybox nc -w 3 127.0.0.1 %d' </dev/null "
        "| tr -d '\\r' | sed -n 's/.*<out>\\([0-9]*\\)<.*/\\1/p'; }" % CMXMM_PORT,
        focus,
        'r=$(ref); echo "@@REF0 ${r:-?}"',
        '[ -n "$r" ] || { echo "@@DONE unknown"; exit 0; }',
        '[ "$r" -gt 0 ] || { echo "@@DONE none"; exit 0; }',
    ]
    if late:
        lines.append('echo "@@DONE late"; sleep 8; fix; exit 0')   # 월패드가 스스로 끊은 뒤 화면만 확인
    lines += [
        f"{conv}; sleep 1",
        'r=$(ref); echo "@@REF1 ${r:-?}"',
        # 1번째 신호 뒤 이미 끊겼으면(월패드 자동 종료와 겹침) 2번째를 보내지 않음
        'if [ -n "$r" ] && [ "$r" -eq 0 ]; then echo "@@DONE ended_auto"; sleep 1; fix; exit 0; fi',
        f"{conv}; sleep 1",
        'r=$(ref); echo "@@REF2 ${r:-?}"',
        'if [ -n "$r" ] && [ "$r" -eq 0 ]; then echo "@@DONE ended"; else echo "@@DONE fail"; fi',
        "fix",
    ]
    return "\n".join(lines) + "\n"


def persist_header(req: str, stamp: bool = True) -> str:
    """월패드 셸을 스캔 동안 열어 두는 부분(망고 셸에서 실행).
    망고: FIFO로 adb shell 하나에 'dfw N' 줄을 보냄 → 월패드: 사진 1장 찍어 @@F..@@E로 출력.
    매 장 adb 접속·월패드 셸 시작(실측 약 0.3초)을 없앰. 촬영은 여전히 한 장씩 차례로(카메라 서비스 동시 요청 없음).
    준비되면 '@@WUP <EOI>'(EOI=1: 파일 끝 JPEG 표시로 완성 확인 가능)를 출력."""
    f = REMOTE_FILE
    wall_fn = (
        'dfw() { echo "@@F $1"; read u0 _ </proc/uptime; '
        'echo "$R" | busybox base64 -d | busybox nc -w 3 127.0.0.1 %d >/dev/null; '
        "read u1 _ </proc/uptime; k=0; "
        # 완성 확인: JPEG 끝 표시(FF D9)가 보이면 바로, 아니면 0.01초씩 다시 확인. 도구가 없으면 크기 비교(0.01초)
        'if [ "$EOI" = 1 ]; then while [ $k -lt 30 ]; do '
        "e=$(busybox tail -c 2 %s 2>/dev/null | busybox od -An -tx1 2>/dev/null | busybox tr -d ' \\r\\n'); "
        '[ "$e" = ffd9 ] && break; busybox usleep 10000; k=$((k+1)); done; '
        "else while [ $k -lt 30 ]; do a=$(busybox stat -c %%s %s 2>/dev/null); busybox usleep 10000; "
        'b=$(busybox stat -c %%s %s 2>/dev/null); [ -n "$a" ] && [ "$a" = "$b" ] && [ "$a" -gt 0 ] && break; '
        "k=$((k+1)); done; fi; "
        "read u2 _ </proc/uptime; busybox base64 %s 2>/dev/null; read u3 _ </proc/uptime; busybox rm -f %s; "
        'echo "@@T $u0 $u1 $u2 $u3"; echo "@@E $1"; }'
    ) % (CMXMM_PORT, f, f, f, f, f)
    eoi_test = ("busybox printf '\\377\\331' >/tmp/df_t 2>/dev/null; "
                "e=$(busybox tail -c 2 /tmp/df_t 2>/dev/null | busybox od -An -tx1 2>/dev/null | busybox tr -d ' \\r\\n'); "
                'if [ "$e" = ffd9 ]; then EOI=1; else EOI=0; fi; busybox rm -f /tmp/df_t; echo "@@WUP $EOI"')
    return "\n".join([
        "pw_start() {",
        "  rm -f /tmp/df_in; mkfifo /tmp/df_in || return 1",
        # adb 출력은 망고 셸의 출력(→ SSH → 애드온)으로 그대로 흘려보냄
        # awk: 월패드의 @@F/@@E 줄이 망고에 닿은 시각(망고 /proc/uptime)을 @@M 줄로 앞에 붙임 →
        # 지연이 월패드→망고(adb/USB) 구간인지, 망고→애드온(SSH/와이파이) 구간인지 나눠 볼 수 있음.
        # 사진 데이터 줄은 모아 두었다가 표시 줄(@@...)이 올 때 한꺼번에 내보냄(fflush)
        ("  adb shell </tmp/df_in 2>&1 | awk '{ if ($0 ~ /@@[FE] [0-9]/) { getline u < \"/proc/uptime\"; "
         "close(\"/proc/uptime\"); split(u, a, \" \"); m = ($0 ~ /@@F/) ? \"F\" : \"E\"; "
         "print \"@@M \" m \" \" a[1] } print; if ($0 ~ /@@/) fflush() }' &") if stamp
        else "  adb shell </tmp/df_in 2>&1 &",
        "  PW=$!",
        "  exec 3>/tmp/df_in",
        "  cat >&3 <<'DFEOF'",
        "busybox stty -echo 2>/dev/null; PS1=''; PS2=''",
        f"R='{req}'",
        wall_fn,
        eoi_test,
        "DFEOF",
        "}",
        'pw() { echo "dfw $1" >&3; }',
        "pq() { exec 3>&- 2>/dev/null; kill $PW 2>/dev/null; rm -f /tmp/df_in; }",
        "pw_start",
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
        self._persist_off_until = 0.0   # 월패드 셸 열어 두기가 실패하면 잠시 예전 방식으로
        self._stamp_ok = True           # 망고 awk 도착 시각 표시가 동작하는지 (안 되면 표시 없이 열어 두기)
        self._partial = 0               # 잘린 사진 누적(애드온 시작 이후) — 완성 확인 간격 점검용
        self._stale = 0                 # 이전 통화의 남은 사진으로 보고 버린 수(누적)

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

    @staticmethod
    def _same_picture(a: bytes, b: bytes) -> bool:
        """두 JPEG가 사실상 같은 화면인지 (1/8 축소 흑백 평균 차이 < 2). 실시간 영상은 잡음 때문에 이보다 큼."""
        if a == b:
            return True
        try:
            x = cv2.imdecode(np.frombuffer(a, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_8)
            y = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_REDUCED_GRAYSCALE_8)
        except Exception:  # noqa: BLE001
            return False
        if x is None or y is None or x.shape != y.shape:
            return False
        return float(np.abs(x.astype(np.int16) - y.astype(np.int16)).mean()) < 2.0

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
        # 이전 통화에서 남은 사진: 통화 영상이 오기 전에 첫 요청에 빈 응답 없이 바로 온 사진은 월패드에 남아 있던
        # 지난 통화의 마지막 화면임 (12/6 19:03 복도에 아무도 없는데 첫 장만 17:41 승원 얼굴 0.829).
        # 그런 사진과 그와 같은 화면은 버림. 영상이 멈춰 같은 화면이 이어 오는 것(연속 판정 부풀림)도 버림
        stale_ref: bytes | None = None
        prev_ok: bytes | None = None
        n_stale = 0
        wp = None
        m_f = m_pend_f = m_pend_e = None   # 망고 도착 시각(@@M)
        queued = -1      # 미리 넣어 둔 요청의 장 번호 (월패드 셸이 앞 장을 끝내자마자 이어서 찍음)
        stages: list[dict] = []    # 정상 프레임의 단계별 시간
        lag: list[float] = []
        treq = time.time()
        tf = t0
        i = 0
        # 월패드 셸 열어 두기: 설정이 켜져 있고, 최근에 실패한 적이 없을 때만 시도
        persist = bool(self.settings.get()["capture"].get("persistent", True)) and \
            time.time() >= self._persist_off_until
        eoi = None
        PERSIST_WAIT = 2.0          # 월패드 셸 준비(@@WUP) 대기 한도
        FRAME_LIMIT = 4.0           # 열어 둔 셸에서 한 장이 이 시간 안에 안 오면 예전 방식으로 전환

        stamp = self._stamp_ok

        def fall_back(why: str):
            nonlocal persist
            persist = False
            if stamp and why == "준비 응답 없음":
                # 망고 awk 표시 단계 때문일 수 있음 → 다음 스캔은 표시 없이 다시 열어 두기 시도
                self._stamp_ok = False
                log.warning("월패드 셸 준비 응답 없음 → 다음부터 망고 도착 시각 표시 없이 시도")
                return
            # 한 번 실패하면 10분 동안은 바로 예전 방식으로 (매 스캔 2초씩 버리지 않게)
            self._persist_off_until = time.time() + 600
            log.warning("월패드 셸 열어 두기 실패(%s) → 사진마다 새로 접속하는 방식으로 진행", why)

        async def request(k: int):
            nonlocal treq
            treq = time.time()
            await send(f"pw {k}\n" if persist else f"cap {k}\n")

        try:
            await send(remote_header(warmup, call))
            if persist:
                await send(persist_header(soap_request_b64(), stamp))
                deadline = time.time() + PERSIST_WAIT
                while persist and eoi is None:
                    left = deadline - time.time()
                    if left <= 0:
                        await send("pq\n")
                        fall_back("준비 응답 없음")
                        break
                    try:
                        line = await asyncio.wait_for(p.stdout.readline(), left)
                    except asyncio.TimeoutError:
                        continue
                    if not line:
                        break
                    mt = re.search(r"@@WUP ([01])\b", line.decode(errors="replace"))
                    if mt:      # (월패드 셸이 입력을 되울려도 '@@WUP $EOI'는 숫자가 아니라 걸리지 않음)
                        eoi = mt.group(1) == "1"
            await request(0)
            while True:
                # 첫 사진 전에는 월패드가 영상 준비까지 요청을 붙잡고 있을 수 있어(실측 최대 3.7초) 넉넉히
                timeout = (FRAME_LIMIT if first_ok is not None else 8.0) if persist else warmup + 20
                try:
                    line = await asyncio.wait_for(p.stdout.readline(), timeout)
                except asyncio.TimeoutError:
                    if persist:
                        # 열어 둔 셸이 멈춤 → 정리하고 같은 장을 예전 방식으로 다시 요청
                        await send("pq\n")
                        fall_back(f"{i}번째 사진 응답 없음")
                        queued = -1
                        buf = None
                        await request(i)
                        continue
                    raise
                if not line:
                    break
                txt = line.decode(errors="replace").strip()
                # 월패드 대화형 셸의 프롬프트 등이 앞에 붙을 수 있어 표시는 줄 안에서 찾음
                # (base64 문자에는 @가 없어 사진 데이터와 섞이지 않음)
                at = txt.find("@@")
                s = txt[at:] if at >= 0 else txt
                if s == "@@READY" or s.startswith("@@WUP"):
                    continue
                if s.startswith("@@M "):
                    try:
                        _, kind, val = s.split()[:3]
                        if kind == "F":
                            m_pend_f = float(val)
                        else:
                            m_pend_e = float(val)
                    except ValueError:
                        pass
                    continue
                if s.startswith("@@T "):
                    try:
                        u = [float(x) for x in s.split()[1:5]]
                        wp = {"shot": u[1] - u[0], "wait": u[2] - u[1], "send": u[3] - u[2]}
                    except (ValueError, IndexError):
                        wp = None
                    continue
                if s.startswith("@@F"):
                    # 다른 장의 늦은 출력(전환 직후 등)은 무시
                    if s.split()[1:2] != [str(i)]:
                        buf = None
                        continue
                    buf = []
                    tf = time.time()
                    if queued != i:
                        lag.append(tf - treq)    # 요청을 보낸 뒤 실행이 시작되기까지 (미리 넣은 요청은 제외)
                    wp = None
                    # 미리 넣기: 얼굴이 보이는 중(쉬지 않고 찍는 중)이면 이 장이 오는 동안 다음 장 요청을 넣어 둠.
                    # 월패드 셸은 명령을 하나씩 차례로 실행하므로 촬영이 겹치지 않음(카메라 서비스 동시 요청 없음).
                    # 와이파이가 잠깐 느려져도 다음 촬영은 멈추지 않고, 찍어 둔 사진이 이어서 도착함
                    if persist and i + 1 < n and first_ok is not None and (not pace or pace() <= 0):
                        queued = i + 1
                        await send(f"pw {queued}\n")
                    m_f, m_pend_f, m_pend_e = m_pend_f, None, None
                elif s.startswith("@@E"):
                    if buf is None or s.split()[1:2] != [str(i)]:
                        buf = None
                        continue
                    data = b""
                    try:
                        data = base64.b64decode("".join(buf or []), validate=False)
                    except Exception:  # noqa: BLE001
                        pass
                    buf = None
                    now = time.time()
                    info = {"cap": round(now - tf, 2), "at": round(now - t0, 2)}
                    if wp and data[:2] == b"\xff\xd8":
                        # 연결·기타 = 애드온에서 잰 한 장 시간 - 월패드 안에서 쓴 시간
                        st = {**wp, "other": (now - tf) - sum(wp.values()), "first": first_ok is None}
                        if m_f is not None and m_pend_e is not None:
                            # 월패드 셸 열어 둠 모드: 망고 도착 시각으로 나눔
                            on_mango = m_pend_e - m_f                    # 망고에서 본 한 장 시간
                            st["usb"] = on_mango - sum(wp.values())      # 월패드→망고 (adb·USB)
                            st["net"] = (now - tf) - on_mango            # 망고→애드온 (SSH·와이파이·애드온 처리)
                        stages.append(st)
                    if data[:2] != b"\xff\xd8":
                        yield {**info, "jpg": None, "status": "empty"}
                    elif data[-2:] != b"\xff\xd9":
                        self._partial += 1
                        yield {**info, "jpg": None, "status": "partial"}
                    elif call and ((first_ok is None and i == n_stale and stale_ref is None) or
                                   (stale_ref is not None and first_ok is None and self._same_picture(data, stale_ref))):
                        # 빈 응답 없이 첫 요청에 바로 온 사진(= 지난 통화 화면), 또는 그와 같은 화면
                        stale_ref = stale_ref or data
                        n_stale += 1
                        self._stale += 1
                        yield {**info, "jpg": None, "status": "stale"}
                    elif prev_ok is not None and data == prev_ok:
                        yield {**info, "jpg": None, "status": "dup"}   # 같은 화면 그대로(영상 멈춤)
                    else:
                        if first_ok is None:
                            first_ok = info["at"]
                            log.info("준비 시간: SSH %.2f초(%s), 첫 사진 %.2f초 (빈 응답 %d번%s), 월패드 셸 %s",
                                     ready_at, "미리 연결" if warm else "새 연결", first_ok, i - n_stale,
                                     f", 지난 통화 화면 {n_stale}장 버림" if n_stale else "",
                                     ("열어 둠(끝 표시 확인)" if eoi else "열어 둠(크기 비교)") if persist
                                     else "사진마다 새로 접속")
                        prev_ok = data
                        yield {**info, "jpg": data, "status": "ok"}
                    i += 1
                    if i >= n:
                        break
                    if persist and queued == i:
                        continue        # 이미 넣어 둔 요청이 월패드에서 진행 중
                    # 영상이 아직 안 나오는 동안은 바로 다시 요청, 나온 뒤엔 pace만큼 쉼
                    if data[:2] != b"\xff\xd8":
                        await asyncio.sleep(0.2)   # 영상 준비 전: 월패드에 요청이 몰리지 않게 살짝 쉼
                    elif pace:
                        # 쉬는 동안에도 0.1초마다 다시 확인 — 방금 프레임에서 얼굴이 잡히면 바로 다음 프레임 요청
                        d, waited = pace(), 0.0
                        while waited < d and pace() > 0:
                            await asyncio.sleep(0.1)
                            waited += 0.1
                    await request(i)
                elif buf is not None and s:
                    buf.append(s)
        finally:
            try:
                if persist:
                    p.stdin.write(b"pq\n")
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
                # 첫 장은 영상 준비 대기가 섞이므로 평균에서 뺌 (첫 장뿐이면 평균 생략)
                use = [x for x in stages if not x["first"]]
                lag2 = lag[1:]
                if use:
                    avg = {k: sum(x[k] for x in use) / len(use) for k in ("shot", "wait", "send", "other")}
                    split = ""
                    sp = [x for x in use if "usb" in x]
                    if sp:
                        split = " [연결·기타 = 월패드→망고 %.2f초 + 망고→애드온 %.2f초]" % (
                            sum(x["usb"] for x in sp) / len(sp), sum(x["net"] for x in sp) / len(sp))
                    log.info("사진 단계별 평균(%d장): 촬영 %.2f초, 파일 확인 %.2f초, 전송 %.2f초, 연결·기타 %.2f초%s, "
                             "요청 지연 %.2f초 (잘린 사진 누적 %d장)",
                             len(use), avg["shot"], avg["wait"], avg["send"], avg["other"], split,
                             sum(lag2) / max(len(lag2), 1), self._partial)
                else:
                    log.info("사진 단계별 평균: 첫 사진뿐이라 생략 (첫 사진은 영상 준비 대기가 섞임)")
                # 느린 사진은 한 장씩 남김 — 어느 구간에서 막혔는지 바로 보이게
                for k, x in enumerate(stages):
                    if not x["first"] and x["other"] > 1.0:
                        log.info("느린 사진 %d번째: 연결·기타 %.2f초%s", k + 1, x["other"],
                                 " (월패드→망고 %.2f초, 망고→애드온 %.2f초)" % (x["usb"], x["net"]) if "usb" in x else "")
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

    async def wallpad_open(self, times=(0.0,)) -> tuple[bool, str]:
        """월패드로 세대현관 열기 (문열림 버튼과 같은 cmxmm 이벤트). times: 보낼 시각들(초). (하나라도 성공했는지, 내용)"""
        if self.mock_dir:
            return True, "mock"
        t0 = time.time()
        try:
            p, warm = await self._take()
            out, _ = await asyncio.wait_for(p.communicate(dooropen_script(times).encode()), 10 + max(times or [0]))
        except Exception as e:  # noqa: BLE001
            log.warning("월패드 문열기 실패: %s", e)
            return False, f"error: {e}"
        line = next((ln for ln in out.decode(errors="replace").splitlines() if ln.startswith("@@OPEN")), "")
        # gSOAP 응답: 상태줄(200) 또는 응답 요소가 있고 Fault가 없으면 성공. 빈 응답(연결 실패)은 실패
        chunks = [c for c in line[len("@@OPEN"):].split("@@S")][:len(times or [0])]
        good = sum(1 for c in chunks if (" 200 " in c or "reqCheckEventResponse" in c) and "Fault" not in c)
        body = chunks[0][chunks[0].find("<"):] if chunks and "<" in chunks[0] else ""
        resp = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()[-80:]
        n = len(times or [0])
        log.info("월패드 문열기: %s %.2f초 (%s, %d/%d번 응답 정상, 응답 %s)", "성공" if good else "실패", time.time() - t0,
                 "미리 연결" if warm else "새 연결", good, n, resp or "없음")
        return good > 0, (f"{good}/{n} " if n > 1 else "") + resp

    async def hangup(self, late: bool = False) -> str:
        """통화 중이면 끊음. 반환: ended / ended_auto / late / none(통화 없음) / fail / unknown / error"""
        if self.mock_dir:
            return "none"
        try:
            # 미리 열어 둔 SSH 연결을 써서 바로 시작(새 접속 0.6~3초를 줄여 월패드 자동 종료와 겹칠 여지를 줄임)
            p, _ = await self._take()
            out, _ = await asyncio.wait_for(p.communicate(hangup_script(late).encode()), 30)
        except Exception as e:  # noqa: BLE001
            log.warning("통화 끊기 실패: %s", e)
            return "error"
        text = out.decode(errors="replace")
        status = next((ln.split()[1] for ln in text.splitlines() if ln.startswith("@@DONE")), "error")
        refs = " ".join(ln.strip() for ln in text.splitlines() if ln.startswith(("@@REF", "@@FOCUS", "@@FIX")))
        if "@@FIX" in text:
            log.warning("통화 끊은 뒤 번호 화면이 떠 있어 닫음 (%s)", refs)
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
