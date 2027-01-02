"""Async tests for TCP, HTTP, and systemd probes using real local servers."""

from __future__ import annotations

import asyncio
import unittest

import aiohttp
from aiohttp import web

from monitor.config import HttpCheck, TcpCheck
from monitor.probes import parse_systemd_show, probe_http, probe_tcp


class TestProbes(unittest.IsolatedAsyncioTestCase):
    async def test_tcp_probe_open_and_closed(self) -> None:
        async def handle_client(reader, writer):
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            res_ok = await probe_tcp(TcpCheck(name="TestTCP", host="127.0.0.1", port=port, timeout=2.0))
            self.assertTrue(res_ok.ok)
            self.assertIsNotNone(res_ok.latency_ms)
        finally:
            server.close()
            await server.wait_closed()

        # Closed port should fail cleanly
        res_fail = await probe_tcp(TcpCheck(name="ClosedTCP", host="127.0.0.1", port=port, timeout=1.0))
        self.assertFalse(res_fail.ok)

    async def test_http_probe_status_and_body_check(self) -> None:
        async def ok_handler(_request):
            return web.Response(text='{"status": "healthy"}', status=200)

        async def err_handler(_request):
            return web.Response(text="Internal error", status=500)

        app = web.Application()
        app.router.add_get("/health", ok_handler)
        app.router.add_get("/fail", err_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        try:
            async with aiohttp.ClientSession() as session:
                res1 = await probe_http(
                    HttpCheck(name="API", url=f"http://127.0.0.1:{port}/health", expected_status=200, contains="healthy"),
                    session,
                )
                self.assertEqual(len(res1), 1)
                self.assertTrue(res1[0].ok)

                res2 = await probe_http(
                    HttpCheck(name="API-Missing", url=f"http://127.0.0.1:{port}/health", expected_status=200, contains="missing_key"),
                    session,
                )
                self.assertFalse(res2[0].ok)

                res3 = await probe_http(
                    HttpCheck(name="API-500", url=f"http://127.0.0.1:{port}/fail", expected_status=200),
                    session,
                )
                self.assertFalse(res3[0].ok)
        finally:
            await runner.cleanup()

    def test_parse_systemd_show(self) -> None:
        ok, detail = parse_systemd_show("ActiveState=active\nSubState=running\n")
        self.assertTrue(ok)
        self.assertEqual(detail, "active (running)")

        ok2, detail2 = parse_systemd_show("ActiveState=failed\nSubState=failed\n")
        self.assertFalse(ok2)
        self.assertEqual(detail2, "failed (failed)")


if __name__ == "__main__":
    unittest.main()
