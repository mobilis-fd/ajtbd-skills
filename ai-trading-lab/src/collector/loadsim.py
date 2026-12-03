"""Local, offline load simulator of the Binance public endpoints used by the recorder (127.0.0.1 only).

Used by the synthetic tests (in a thread) and by the load bench (as a separate process, so its CPU does not compete
with the recorder under test). It never connects anywhere.

Spot WS  /spot/stream          bookTicker for BTC/ETH/SOL at a configurable aggregate rate (profile), 1m klines for 9
                               symbols (unclosed update every 2 s, closed bar every `bar_s`)
USD-M WS /fut/market/stream    markPrice@1s for BTC/ETH/SOL, forceOrder
REST     /api/v3/time, /fapi/v1/openInterest, /fapi/v1/fundingRate, /api/v3/klines with fault knobs

Every bookTicker/markPrice message carries "_st" = simulator send time in ns (same machine clock), so the bench can
measure receive latency exactly. Real Binance messages do not have this field.

    python -m src.collector.loadsim --profile 600 --info-file sim.json      (prints ports into sim.json)
    profile: "600" (constant msg/s) or "600:60,3000:5,600:60" (rate:seconds segments, last one repeats)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import socket
import threading
import time
from pathlib import Path

BOOK = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
WEIGHTS = {"BTCUSDT": 0.58, "ETHUSDT": 0.32, "SOLUSDT": 0.10}     # pilot shares 27.9 / 15.6 / 4.6 M updates
KLINE = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT", "LTCUSDT"]
PRICE = {"BTCUSDT": 92000.0, "ETHUSDT": 3100.0, "SOLUSDT": 140.0}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def parse_profile(p: str | float | int) -> list[tuple[float, float]]:
    if isinstance(p, (int, float)):
        return [(float(p), 1e12)]
    segs = []
    for part in str(p).split(","):
        if ":" in part:
            r, d = part.split(":")
            segs.append((float(r), float(d)))
        else:
            segs.append((float(part), 1e12))
    return segs


class LoadSim:
    """Knobs (set at construction or live through .k):
    profile            aggregate bookTicker msg/s, see parse_profile
    bar_s              seconds per closed kline bar (60 = real minutes, bar open = wall-clock minute)
    synthetic_bars     True: bar open times are a synthetic minute sequence (fast tests), False: wall clock
    skip_bars          set of bar indices never sent on WS (gap, recoverable by REST)
    spot_drop_at_s     list of elapsed seconds at which the spot WS is closed by the server (abrupt)
    malformed_at_s     list of elapsed seconds at which one non-JSON frame is sent on spot
    fut_enabled        send markPrice/forceOrder
    oi_delay_s         delay of openInterest responses       oi_fail_first   first N OI requests -> HTTP 500
    oi_status          fixed HTTP status for OI (200 normal)
    rest_429_first     first N REST requests of any kind -> 429 with Retry-After: retry_after_s
    status_451         every REST request -> 451 (restricted location)
    ws_451             spot WS handshake refused with HTTP 451
    klines_fail_first  first N /api/v3/klines requests -> HTTP 500
    time_delay_s       delay of /api/v3/time            server_time_offset_ms  offset of serverTime
    """

    def __init__(self, **knobs):
        self.ws_port, self.http_port = free_port(), free_port()
        self.k = {"profile": 300, "bar_s": 60, "synthetic_bars": False, "skip_bars": set(), "spot_drop_at_s": [],
                  "malformed_at_s": [], "fut_enabled": True, "oi_delay_s": 0.0, "oi_fail_first": 0, "oi_status": 200,
                  "rest_429_first": 0, "retry_after_s": 1, "status_451": False, "ws_451": False,
                  "klines_fail_first": 0, "time_delay_s": 0.0, "server_time_offset_ms": 0, "forceorder_every_s": 0.2}
        self.k.update(knobs)
        self.k["skip_bars"] = set(self.k["skip_bars"])
        self.sent = {"bookTicker": {s: 0 for s in BOOK}, "kline_closed": 0, "kline_open": 0, "markPrice": 0,
                     "forceOrder": 0, "malformed": 0, "spot_connections": 0, "spot_drops": 0}
        self.rest = {"requests": 0, "oi": 0, "klines": 0, "time": 0, "funding": 0}
        self.send_lag = {"max_s": 0.0, "behind_msgs_max": 0}
        self.t0 = time.monotonic()
        self.base_open_ms = int(time.time() // 60 * 60_000) - 600 * 60_000
        self.funding = [{"symbol": s, "fundingTime": int(time.time() * 1000) // 28_800_000 * 28_800_000 - i * 28_800_000,
                         "fundingRate": "0.00010000", "markPrice": "1"} for s in BOOK for i in range(3)]
        self._ready = threading.Event()
        self._loop = None
        self._stop = None
        self._u = {s: 0 for s in BOOK}
        self._drops_done: set = set()

    @property
    def endpoints(self) -> dict:
        return {"spot_ws": f"ws://127.0.0.1:{self.ws_port}/spot/stream?streams=",
                "fut_ws": f"ws://127.0.0.1:{self.ws_port}/fut/market/stream?streams=",
                "spot_rest": f"http://127.0.0.1:{self.http_port}", "fut_rest": f"http://127.0.0.1:{self.http_port}"}

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    def rate_at(self, t: float) -> float:
        segs = parse_profile(self.k["profile"])
        total = sum(d for _, d in segs)
        if total < 1e11:
            t = t % total if t > total and segs[-1][1] < 1e11 else t
        acc = 0.0
        for r, d in segs:
            if t < acc + d:
                return r
            acc += d
        return segs[-1][0]

    # ------------------------------------------------------------------ WS
    async def _ws(self, ws):
        import websockets
        path = ws.request.path
        try:
            if path.startswith("/spot"):
                await self._spot(ws)
            else:
                await self._fut(ws)
        except websockets.ConnectionClosed:
            pass

    def _book_msg(self, s: str) -> str:
        self._u[s] += 1
        p = PRICE[s]
        return ('{"stream":"%s@bookTicker","data":{"u":%d,"s":"%s","b":"%.2f","B":"1.23400000","a":"%.2f",'
                '"A":"0.56700000","_st":%d}}' % (s.lower(), self._u[s], s, p, p + 0.01, time.time_ns()))

    def _kline_msg(self, s: str, idx: int, closed: bool) -> str:
        if self.k["synthetic_bars"]:
            t = self.base_open_ms + idx * 60_000
        else:
            t = int(time.time() // 60 * 60_000) - (60_000 if closed else 0)
        return json.dumps({"stream": f"{s.lower()}@kline_1m", "data": {
            "e": "kline", "E": int(time.time() * 1000), "s": s,
            "k": {"t": t, "T": t + 59_999, "s": s, "i": "1m", "x": closed, "L": idx, "o": "1", "c": "1", "h": "1",
                  "l": "1", "v": "10", "n": 5, "q": "10", "V": "5", "Q": "5"}}}, separators=(",", ":"))

    async def _spot(self, ws):
        self.sent["spot_connections"] += 1
        conn_t0 = self.elapsed()
        carry = 0.0
        acc = {s: 0.0 for s in BOOK}
        last = time.monotonic()
        next_upd = time.monotonic() + 2.0
        bar_idx = int(self.elapsed() // self.k["bar_s"])
        next_bar = self.t0 + (bar_idx + 1) * self.k["bar_s"]
        while True:
            el = self.elapsed()
            for d in self.k["spot_drop_at_s"]:
                if d not in self._drops_done and el >= d and conn_t0 < d:
                    self._drops_done.add(d)
                    self.sent["spot_drops"] += 1
                    await ws.close(code=1011, reason="sim drop")
                    return
            for m in list(self.k["malformed_at_s"]):
                if el >= m:
                    self.k["malformed_at_s"].remove(m)
                    await ws.send("{not json")
                    self.sent["malformed"] += 1
            now = time.monotonic()
            dt, last = now - last, now
            carry += self.rate_at(el) * dt
            n = int(carry)
            carry -= n
            if carry > 50_000:          # cannot keep up (client backpressure): count, do not accumulate forever
                self.send_lag["behind_msgs_max"] = max(self.send_lag["behind_msgs_max"], int(carry))
            for s in BOOK:
                acc[s] += n * WEIGHTS[s]
            for s in BOOK:
                m = int(acc[s])
                acc[s] -= m
                for _ in range(m):
                    await ws.send(self._book_msg(s))
                self.sent["bookTicker"][s] += m
            if now >= next_upd:
                next_upd += 2.0
                for s in KLINE:
                    await ws.send(self._kline_msg(s, bar_idx, False))
                    self.sent["kline_open"] += 1
            if now >= next_bar:
                if bar_idx not in self.k["skip_bars"]:
                    for s in KLINE:
                        await ws.send(self._kline_msg(s, bar_idx, True))
                        self.sent["kline_closed"] += 1
                bar_idx += 1
                next_bar += self.k["bar_s"]
            lag = time.monotonic() - now
            self.send_lag["max_s"] = max(self.send_lag["max_s"], lag)
            await asyncio.sleep(0.01)

    async def _fut(self, ws):
        if not self.k["fut_enabled"]:
            await asyncio.sleep(10**6)
            return
        nxt = time.monotonic()
        nfo = time.monotonic()
        while True:
            now_ms = int(time.time() * 1000)
            if time.monotonic() >= nxt:
                nxt += 1.0
                for s in BOOK:
                    await ws.send(json.dumps({"stream": f"{s.lower()}@markPrice@1s", "data": {
                        "e": "markPriceUpdate", "E": now_ms, "s": s, "p": "%.2f" % PRICE[s], "i": "%.2f" % PRICE[s],
                        "P": "%.2f" % PRICE[s], "r": "0.00010000", "T": (now_ms // 28_800_000 + 1) * 28_800_000,
                        "_st": time.time_ns()}}, separators=(",", ":")))
                    self.sent["markPrice"] += 1
            if self.k["forceorder_every_s"] and time.monotonic() >= nfo:
                nfo += self.k["forceorder_every_s"]
                await ws.send(json.dumps({"stream": "btcusdt@forceOrder", "data": {
                    "e": "forceOrder", "E": now_ms, "o": {"s": "BTCUSDT", "S": "SELL", "q": "0.01", "p": "99", "T": now_ms}}}))
                self.sent["forceOrder"] += 1
            await asyncio.sleep(0.05)

    async def _process_request(self, connection, request):
        if self.k["ws_451"] and request.path.startswith("/spot"):
            return connection.respond(451, "Service unavailable from a restricted location\n")
        return None

    # ------------------------------------------------------------------ REST
    async def _http(self, req):
        from aiohttp import web
        p, q = req.path, req.query
        self.rest["requests"] += 1
        if self.k["status_451"]:
            return web.Response(status=451, text='{"code":0,"msg":"Service unavailable from a restricted location"}')
        if self.k["rest_429_first"] > 0:
            self.k["rest_429_first"] -= 1
            return web.json_response({"code": -1003, "msg": "Too many requests"}, status=429,
                                     headers={"Retry-After": str(self.k["retry_after_s"])})
        if p.endswith("/time"):
            self.rest["time"] += 1
            await asyncio.sleep(self.k["time_delay_s"])
            return web.json_response({"serverTime": int(time.time() * 1000) + self.k["server_time_offset_ms"]})
        if p == "/fapi/v1/openInterest":
            self.rest["oi"] += 1
            if self.k["oi_fail_first"] > 0:
                self.k["oi_fail_first"] -= 1
                return web.json_response({"code": -1}, status=500)
            if self.k["oi_status"] != 200:
                return web.json_response({"code": -1}, status=self.k["oi_status"])
            await asyncio.sleep(self.k["oi_delay_s"])
            return web.json_response({"symbol": q["symbol"], "openInterest": "123.4", "time": int(time.time() * 1000)})
        if p == "/fapi/v1/fundingRate":
            self.rest["funding"] += 1
            ev = sorted([e for e in self.funding if e["symbol"] == q["symbol"]], key=lambda e: e["fundingTime"])
            if "startTime" in q:
                ev = [e for e in ev if e["fundingTime"] >= int(q["startTime"])]
            else:
                ev = ev[-int(q.get("limit", 100)):]
            return web.json_response(ev)
        if p == "/api/v3/klines":
            self.rest["klines"] += 1
            if self.k["klines_fail_first"] > 0:
                self.k["klines_fail_first"] -= 1
                return web.json_response({"code": -1}, status=500)
            a, b = int(q["startTime"]), int(q["endTime"])
            rows = [[t, "1", "1", "1", "1", "10", t + 59_999, "10", 5, "5", "5", "0"] for t in range(a, b + 1, 60_000)]
            return web.json_response(rows)
        return web.json_response({}, status=404)

    async def _serve(self, info_file: str | None = None):
        import websockets
        from aiohttp import web
        app = web.Application()
        app.router.add_route("GET", "/{tail:.*}", self._http)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.http_port).start()
        self._stop = asyncio.Event()
        async with websockets.serve(self._ws, "127.0.0.1", self.ws_port, process_request=self._process_request,
                                    ping_interval=20, ping_timeout=60, max_queue=None):
            self._ready.set()
            while not self._stop.is_set():
                if info_file:
                    Path(info_file).write_text(json.dumps(self.info()))
                try:
                    await asyncio.wait_for(self._stop.wait(), 1.0)
                except asyncio.TimeoutError:
                    pass
            if info_file:
                Path(info_file).write_text(json.dumps(self.info()))
        await runner.cleanup()

    def info(self) -> dict:
        return {"endpoints": self.endpoints, "sent": self.sent, "rest": self.rest, "send_lag": self.send_lag,
                "elapsed_s": self.elapsed(), "profile": str(self.k["profile"])}

    def start(self) -> "LoadSim":
        def run():
            self._loop = asyncio.new_event_loop()
            try:
                self._loop.run_until_complete(self._serve())
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()
        assert self._ready.wait(10), "simulator did not start"
        self.t0 = time.monotonic()
        return self

    def stop(self) -> None:
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="300")
    ap.add_argument("--bar-s", type=float, default=60)
    ap.add_argument("--info-file", required=True)
    ap.add_argument("--duration", type=float, default=3600)
    a = ap.parse_args(argv)
    sim = LoadSim(profile=a.profile, bar_s=a.bar_s)

    async def go():
        t = asyncio.create_task(sim._serve(a.info_file))
        await asyncio.sleep(a.duration)
        sim._stop.set()
        await t
    sim.t0 = time.monotonic()
    asyncio.run(go())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
