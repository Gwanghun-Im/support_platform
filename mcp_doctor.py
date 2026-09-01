"""MCP 진단 — 어느 단계에서 멈추는지 짚는다. 유료 검색은 호출하지 않는다.

    .venv/bin/python mcp_doctor.py

각 단계에 워치독(별도 스레드)이 붙어, 지정 시간 넘게 안 끝나면 'STALL HERE'를 찍는다.
멈추는 단계가 곧 원인 위치다:
  1) node/npx 자체         → node 미설치·PATH 문제
  2) npx tavily-mcp 기동    → npm 레지스트리/네트워크·패키지 해석
  3) MCP 핸드셰이크+ListTools → stdio 파이프/프로토콜 (유료 호출 아님)
  4) 키리스 tool 호출+종료   → 세션/프로세스트리 종료
  5) uvicorn 조건 재현       → 메인 이벤트루프 + 워커스레드 nested 실행
"""

import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


class watchdog:
    """with 블록이 limit 초 넘게 안 끝나면 STALL 경고를 찍는다(블록은 안 죽임 — 사람이 Ctrl+C)."""

    def __init__(self, label, limit):
        self.label, self.limit, self._done = label, limit, threading.Event()

    def __enter__(self):
        self.t0 = time.time()
        threading.Thread(target=self._watch, daemon=True).start()
        return self

    def _watch(self):
        if not self._done.wait(self.limit):
            print(f"  ⏱  STALL HERE >{self.limit}s → [{self.label}] 가 원인 위치입니다. Ctrl+C 로 끊으세요.", flush=True)

    def __exit__(self, *a):
        self._done.set()
        print(f"  ✓ [{self.label}] {time.time()-self.t0:.2f}s", flush=True)


def step(n, label):
    print(f"\n[{n}] {label}", flush=True)


# ── 1) node/npx ────────────────────────────────────────────────────────────
step(1, "node/npx 존재")
for cmd in ("node", "npx"):
    try:
        v = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=15)
        print(f"  {cmd} {v.stdout.strip() or v.stderr.strip()}")
    except Exception as e:  # noqa: BLE001
        print(f"  ✗ {cmd}: {type(e).__name__} {e} — 여기서 막히면 node 미설치/PATH 문제")

# ── 2) npx tavily-mcp 기동 (배너만 확인, MCP 통신 X) ─────────────────────────
step(2, "npx tavily-mcp 기동(배너 대기)")
with watchdog("npx tavily-mcp 기동", 60):
    try:
        p = subprocess.Popen(
            ["npx", "-y", "tavily-mcp@latest"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ},  # TAVILY_API_KEY 포함
        )
        # 서버는 stderr 로 'running on stdio' 배너를 낸다 — 그거 한 줄 대기
        line = p.stderr.readline().decode(errors="replace").strip()
        print(f"  banner: {line!r}")
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            print("  ⚠ terminate 후에도 안 죽음 → 프로세스트리 종료 문제 가능")
            p.kill()
    except Exception as e:  # noqa: BLE001
        print(f"  ✗ {type(e).__name__} {e}")

# ── 3~4) 실제 어댑터 경로 (connect_mcp) ──────────────────────────────────────
from klafi.tool.mcp import connect_mcp  # noqa: E402
from klafi.core.context import ExecutionContext, bind_context  # noqa: E402
from common.bootstrap import _load_env  # noqa: E402

_load_env()
CFG = os.path.join(HERE, "common", "config", "mcp.yaml")

step(3, "connect_mcp → get_tools (ListTools, 유료 호출 아님)")
mt = None
with watchdog("MCP 핸드셰이크+ListTools", 60):
    mt = connect_mcp(CFG)
    print("  tools:", [t.name for t in mt.all()])

step(4, "키리스 non-search tool 호출+세션종료 (네트워크/유료 없음)")
if mt:
    tools = {t.name: t for t in mt.all()}
    target = next((n for n in tools if "search" not in n and "extract" not in n), None)
    if target:
        perm = tools[target]._permission
        with watchdog(f"call+teardown [{target}]", 60):
            with bind_context(ExecutionContext.new(security_context={"permissions": [perm]})):
                r = tools[target].run()
            print("  result:", str(r)[:100])

# ── 5) uvicorn 조건 재현: 메인 이벤트루프 + sync endpoint(threadpool) ─────────
step(5, "uvicorn 재현: 메인루프 하에서 nested-thread tool 실행")
import asyncio  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402

if mt and target:
    def sync_endpoint():          # uvicorn 이 sync endpoint 를 threadpool 에서 부름
        def call():               # _timeout_sync 가 또 스레드에서 실행
            with bind_context(ExecutionContext.new(security_context={"permissions": [perm]})):
                return tools[target].run()
        with ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(call).result(timeout=60)

    async def amain():
        with watchdog("메인루프+nested tool", 70):
            loop = asyncio.get_running_loop()
            r = await loop.run_in_executor(None, sync_endpoint)
            print("  result:", str(r)[:100])

    asyncio.run(amain())

# ── 6) 실제 tavily_search (큰 응답) — uvicorn 조건 재현 ──────────────────────
#    유료 소액 호출. hang 의 실제 동작을 그대로 재현하는 결정적 테스트.
#    (echo/키리스는 응답이 작아 안 걸리고, 큰 검색 응답의 stdio 되읽기에서 막히는지 본다.)
step(6, "실제 tavily_search 큰 응답 (유료 소액) — 메인루프+nested")
if mt:
    tools = {t.name: t for t in mt.all()}
    st = next((n for n in tools if "search" in n), None)
    if st:
        sperm = tools[st]._permission

        def sync_search():
            def call():
                with bind_context(ExecutionContext.new(security_context={"permissions": [sperm]})):
                    return tools[st].run(query="오늘 서울 날씨")
            with ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(call).result(timeout=90)

        async def asearch():
            with watchdog(f"실제 검색 [{st}]", 30):  # 2.5s 면 정상, 30s 넘으면 여기가 원인
                loop = asyncio.get_running_loop()
                r = await loop.run_in_executor(None, sync_search)
                print("  result len:", len(str(r)), "chars")

        asyncio.run(asearch())

# ── 7) 서버 조건 100% 재현: uvloop 메인루프 + nested + 실제 tavily_search ─────
#    uvicorn[standard] 는 기본 uvloop. step6(stdlib)이 통과해도 여기서 STALL 이면
#    'uvloop 메인 + 워커스레드 stdlib asyncio.run 서브프로세스(npx→node)' 충돌이 원인.
step(7, "uvloop 메인루프 + nested + 실제 tavily_search (서버 조건 재현)")
try:
    import uvloop  # uvicorn[standard] 에 포함
except ImportError:
    print("  uvloop 미설치 — 서버가 stdlib 루프면 이 단계는 무의미(skip).")
else:
    if mt and st:
        def sync_search7():
            def call():
                with bind_context(ExecutionContext.new(security_context={"permissions": [sperm]})):
                    return tools[st].run(query="오늘 서울 날씨")
            with ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(call).result(timeout=90)

        async def asearch7():
            with watchdog(f"uvloop+실제검색 [{st}]", 30):
                loop = asyncio.get_running_loop()
                print("  loop:", type(loop).__module__)  # uvloop.Loop 이어야 재현
                r = await loop.run_in_executor(None, sync_search7)
                print("  result len:", len(str(r)), "chars")

        uvloop.install()  # 메인스레드를 uvloop 으로 (서버와 동일)
        asyncio.run(asearch7())

print("\n완료. 'STALL HERE' 가 찍힌 단계가 원인 위치입니다.")
print("- [7] 만 STALL(6은 통과) → uvloop 메인 + 워커스레드 subprocess 충돌 확정.")
print("    → 즉효 회피: 서버를 `uvicorn ... --loop asyncio` 로 실행. 근본수정: KLAFI 가 MCP 를 전용 루프 스레드에서 실행.")
print("- [6][7] 모두 통과 → MCP 정상. hang 은 다른 요인 → report 를 20s 타임아웃으로 재실행해 에러 확인.")
