"""Local fake of the Binance public endpoints used by the recorder (WS + REST on 127.0.0.1). Test-only."""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import pandas as pd


def _port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


BOOK = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
KLINE = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT", "LTCUSDT"]


class FakeExchange:
    """Knobs (set before start or live):
    spot_drop_at_s    close the spot WS once after N s (server-side abrupt close)
    malformed_at_s    send one non-JSON frame on spot after N s
    skip_kline_index  skip this synthetic bar index (creates a 1-bar gap, back-fillable via REST)
    fut_silent        futures WS accepts but never sends anything
    mark_omit         symbols that never get markPrice
    oi_status         HTTP status for openInterest (500 -> REST error path)
    time_delay_s      delay of /api/v3/time responses
    new_funding_at_s  publish one new realized funding event after N s
    """

    def __init__(self, **knobs):
        self.ws_port, self.http_port = _port(), _port()
        self.k = {"spot_drop_at_s": None, "malformed_at_s": None, "skip_kline_index": None, "fut_silent": False,
                  "mark_omit": [], "oi_status": 200, "time_delay_s": 0.0, "new_funding_at_s": None,
                  "book_interval_s": 0.05, "server_time_offset_ms": 0, "kline_interval_s": 0.5}
        self.k.update(knobs)
        self.sent = {"bookTicker": {s: 0 for s in BOOK}, "kline": 0, "markPrice": 0, "forceOrder": 0, "malformed": 0}
        self.t0 = None
        self.base_open = int(pd.Timestamp.now(tz="UTC").floor("min").value // 10**6) - 300 * 60_000
        self.funding = [{"symbol": s, "fundingTime": int(pd.Timestamp("2026-12-02 08:00", tz="UTC").value // 10**6) - i * 8 * 3600_000,
                         "fundingRate": "0.00010000", "markPrice": "1"} for s in BOOK for i in range(3)]
        self._loop = None
        self._ready = threading.Event()
        self._dropped = False

    # ------------------------------------------------------------------ endpoints for Recorder(endpoints=...)
    @property
    def endpoints(self) -> dict:
        return {"spot_ws": f"ws://127.0.0.1:{self.ws_port}/spot/stream?streams=",
                "fut_ws": f"ws://127.0.0.1:{self.ws_port}/fut/market/stream?streams=",
                "spot_rest": f"http://127.0.0.1:{self.http_port}", "fut_rest": f"http://127.0.0.1:{self.http_port}"}

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    # ------------------------------------------------------------------ WS
    async def _ws(self, ws):
        path = ws.request.path
        if path.startswith("/spot"):
            await self._spot(ws)
        else:
            await self._fut(ws)

    async def _spot(self, ws):
        u, i, next_k = 0, 0, time.monotonic()
        while True:
            if self.k["spot_drop_at_s"] is not None and not self._dropped and self.elapsed() > self.k["spot_drop_at_s"]:
                self._dropped = True
                await ws.close(code=1011, reason="fake drop")
                return
            if self.k["malformed_at_s"] is not None and self.elapsed() > self.k["malformed_at_s"]:
                self.k["malformed_at_s"] = None
                await ws.send("{not json")
                self.sent["malformed"] += 1
            for s in BOOK:
                u += 1
                await ws.send(json.dumps({"stream": f"{s.lower()}@bookTicker", "data": {
                    "u": u, "s": s, "b": "100.00", "B": "1", "a": "100.01", "A": "2"}}))
                self.sent["bookTicker"][s] += 1
            if time.monotonic() >= next_k:
                next_k += self.k["kline_interval_s"]
                if i != self.k["skip_kline_index"]:
                    t = self.base_open + i * 60_000
                    for s in KLINE:
                        await ws.send(json.dumps({"stream": f"{s.lower()}@kline_1m", "data": {
                            "e": "kline", "E": int(time.time() * 1000), "s": s,
                            "k": {"t": t, "T": t + 59_999, "s": s, "x": True, "L": i, "o": "1", "c": "1"}}}))
                        self.sent["kline"] += 1
                i += 1
            await asyncio.sleep(self.k["book_interval_s"])

    async def _fut(self, ws):
        if self.k["fut_silent"]:
            await asyncio.sleep(3600)
            return
        n = 0
        while True:
            now = int(time.time() * 1000)
            for s in BOOK:
                if s in self.k["mark_omit"]:
                    continue
                await ws.send(json.dumps({"stream": f"{s.lower()}@markPrice@1s", "data": {
                    "e": "markPriceUpdate", "E": now, "s": s, "p": "100", "i": "100.1", "P": "100", "r": "0.0001",
                    "T": now + 3600_000}}))
                self.sent["markPrice"] += 1
            if n % 5 == 0:
                await ws.send(json.dumps({"stream": "btcusdt@forceOrder", "data": {
                    "e": "forceOrder", "E": now, "o": {"s": "BTCUSDT", "S": "SELL", "q": "0.01", "p": "99", "T": now}}}))
                self.sent["forceOrder"] += 1
            n += 1
            await asyncio.sleep(0.2)

    # ------------------------------------------------------------------ REST
    async def _http(self, req):
        from aiohttp import web
        p, q = req.path, req.query
        if p.endswith("/time"):
            await asyncio.sleep(self.k["time_delay_s"])
            return web.json_response({"serverTime": int(time.time() * 1000) + self.k["server_time_offset_ms"]})
        if p == "/fapi/v1/openInterest":
            if self.k["oi_status"] != 200:
                return web.json_response({"code": -1}, status=self.k["oi_status"])
            return web.json_response({"symbol": q["symbol"], "openInterest": "123.4", "time": int(time.time() * 1000)})
        if p == "/fapi/v1/fundingRate":
            if self.k["new_funding_at_s"] is not None and self.elapsed() > self.k["new_funding_at_s"]:
                self.k["new_funding_at_s"] = None
                ft = int(time.time() * 1000) - 1000
                self.funding += [{"symbol": s, "fundingTime": ft, "fundingRate": "0.00020000", "markPrice": "1"} for s in BOOK]
            ev = sorted([e for e in self.funding if e["symbol"] == q["symbol"]], key=lambda e: e["fundingTime"])
            if "startTime" in q:
                ev = [e for e in ev if e["fundingTime"] >= int(q["startTime"])]
            else:
                ev = ev[-int(q.get("limit", 100)):]
            return web.json_response(ev)
        if p == "/api/v3/klines":
            a, b = int(q["startTime"]), int(q["endTime"])
            rows = [[t, "1", "1", "1", "1", "0", t + 59_999, "0", 0, "0", "0", "0"] for t in range(a, b + 1, 60_000)]
            return web.json_response(rows)
        return web.json_response({}, status=404)

    async def _serve(self):
        import websockets
        from aiohttp import web
        app = web.Application()
        app.router.add_route("GET", "/{tail:.*}", self._http)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.http_port).start()
        async with websockets.serve(self._ws, "127.0.0.1", self.ws_port):
            self._ready.set()
            await asyncio.Future()

    def start(self) -> "FakeExchange":
        self.t0 = time.monotonic()

        def run():
            self._loop = asyncio.new_event_loop()
            try:
                self._loop.run_until_complete(self._serve())
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()
        assert self._ready.wait(10), "fake exchange did not start"
        return self
