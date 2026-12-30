import asyncio
import json
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pobot.olymp_client import (
    OlympClient, clean_token, connection_headers, looks_like_auth_failure,
    parse_ticks, redact, rejection_text, subscribe_messages,
)

TOKEN = "olymp-test-token-value-do-not-leak"
T0 = 1_800_000_000.0


class FakeWS:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []

    async def send(self, text):
        self.sent.append(text)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.incoming:
            return self.incoming.pop(0)
        await asyncio.sleep(30)
        raise StopAsyncIteration


class FakeConn:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *args):
        return False


def _cfg(token=TOKEN, variant="pair"):
    return SimpleNamespace(
        olymp_token=token, symbols=["EURUSD", "USDCHF"],
        olymp_variant=variant, olymp_url="", olymp_session_init=False,
        olymp_gap_ms=0, olymp_pairs_per=2, olymp_stagger_ms=0)


class OlympParseTests(unittest.TestCase):
    def test_token_accepts_cookie_header_and_raw_value(self):
        self.assertEqual(clean_token(TOKEN), TOKEN)
        self.assertEqual(
            clean_token(f"Cookie: access_token={TOKEN}; other=abc"),
            TOKEN)
        self.assertEqual(clean_token(f"access_token={TOKEN}"), TOKEN)

    def test_headers_send_cookie_origin_and_browser_user_agent(self):
        headers = connection_headers(TOKEN)
        self.assertEqual(headers["Cookie"], f"access_token={TOKEN}")
        self.assertEqual(headers["Origin"], "https://olymptrade.com")
        self.assertIn("Mozilla/5.0", headers["User-Agent"])

    def test_subscribe_includes_uuid_and_pair_object(self):
        frames = [json.loads(text)[0] for text in subscribe_messages("USDCHF")]
        self.assertEqual([frame["e"] for frame in frames], [12, 280])
        for frame in frames:
            self.assertEqual(frame["t"], 2)
            self.assertEqual(frame["d"], [{"pair": "USDCHF"}])
            self.assertEqual(len(frame["uuid"]), 18)
            self.assertTrue(frame["uuid"].isalnum())

    def test_parser_reads_ticks_and_alternate_field_names(self):
        message = [{"e": 1, "d": [
            {"p": "EURUSD", "q": 1.10123, "t": T0},
            {"pair": "USD/CHF", "price": "0.901", "time": T0},
            {"p": "EURUSD_OTC", "q": 1.2, "t": T0},
        ]}]
        got = parse_ticks(message)
        self.assertEqual([(s, p) for s, p, _t in got], [("EURUSD", 1.10123), ("USDCHF", 0.901)])

    def test_parser_accepts_a_single_object_and_bytes_are_handled_by_client(self):
        got = parse_ticks({"e": "1", "d": {"p": "EURUSD", "q": 1.2, "t": T0}})
        self.assertEqual(got[0][0], "EURUSD")

    def test_auth_failure_text_is_detected(self):
        self.assertTrue(looks_like_auth_failure([{"e": 0, "error": "unauthorized"}]))
        self.assertFalse(looks_like_auth_failure([{"e": 1, "d": [{"p": "EURUSD", "q": 1.1}]}]))

    def test_pairs_variant_sends_a_list_of_pair_names(self):
        frame = json.loads(subscribe_messages("EURUSD", "pairs")[0])[0]
        self.assertEqual(frame["d"], ["EURUSD"])

    def test_rejection_text_reads_error_fields(self):
        self.assertIn("error=pair not found", rejection_text(
            {"e": 12, "d": [{"pair": "EURUSD", "error": "pair not found"}]}))
        self.assertIsNone(rejection_text({"e": 12, "d": [{"pair": "EURUSD"}]}))

    def test_redact_hides_token_cookie_and_session_fields(self):
        raw = json.dumps({
            "Cookie": f"access_token={TOKEN}",
            "access_token": TOKEN,
            "session": "sess-secret",
            "note": TOKEN,
        })
        safe = redact(raw, TOKEN)
        self.assertNotIn(TOKEN, safe)
        self.assertNotIn("sess-secret", safe)
        self.assertIn("<redacted>", safe)


class OlympClientTests(unittest.IsolatedAsyncioTestCase):
    async def _run_with(self, incoming, debug=False, wait=0.05, variant="pair"):
        ws = FakeWS(incoming)
        client = OlympClient(_cfg(variant=variant), debug=debug, tick_wait_s=wait,
                             connect=lambda headers: FakeConn(ws))
        got = []
        client.on_tick = lambda symbol, bid, ask, point: got.append((symbol, bid))
        task = asyncio.create_task(client.run())
        await asyncio.sleep(0.12)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        return client, ws, got

    async def test_tick_fixture_is_saved_and_subscribe_is_sent(self):
        tick = json.dumps([{"e": 1, "d": [{"p": "EURUSD", "q": 1.085, "t": T0}]}])
        client, ws, got = await self._run_with([tick])
        self.assertEqual(got, [("EURUSD", 1.085)])
        self.assertEqual(client.ticks, 1)
        sent = [json.loads(text)[0]["e"] for text in ws.sent]
        self.assertIn(12, sent)
        self.assertIn(280, sent)
        self.assertIn(90, sent)
        self.assertTrue(all("uuid" in json.loads(text)[0] for text in ws.sent))

    async def test_unknown_event_is_counted_once_and_no_tick_warns(self):
        unknown = json.dumps([{"e": 777, "d": []}])
        with self.assertLogs("olymp", level="INFO") as captured:
            client, _ws, got = await self._run_with([unknown, unknown], wait=0.05)
        self.assertEqual(got, [])
        self.assertEqual(client.unknown_events["777"], 2)
        text = "\n".join(captured.output)
        self.assertEqual(text.count("event 777 seen"), 1)
        self.assertIn("no ticks arrived", text)
        self.assertIn("e777 x2", text)
        self.assertNotIn(TOKEN, text)

    async def test_auth_failure_frame_warns_without_printing_token(self):
        frame = json.dumps([{"e": 3, "error": "unauthorized", "token": TOKEN}])
        with self.assertLogs("olymp", level="INFO") as captured:
            client, _ws, _got = await self._run_with([frame], wait=0.2)
        self.assertTrue(client.auth_failed)
        text = "\n".join(captured.output)
        self.assertIn("auth failed", text)
        self.assertNotIn(TOKEN, text)

    async def test_debug_prints_incoming_frames_not_the_subscribe_batch(self):
        frame = json.dumps([{"e": 55, "d": [{"access_token": TOKEN, "session": "abc"}]}])
        with self.assertLogs("olymp", level="INFO") as captured:
            await self._run_with([frame], debug=True, wait=0.2)
        text = "\n".join(captured.output)
        self.assertIn("olymp debug in 01", text)
        self.assertIn("subscribe frames", text)
        self.assertNotIn("olymp debug 01 out", text)
        self.assertNotIn(TOKEN, text)
        self.assertIn("<redacted>", text)

    async def test_subscribe_rejection_is_logged_without_debug(self):
        frame = json.dumps([{"e": 12, "d": [{"pair": "EURUSD", "error": "pair not found", "token": TOKEN}]}])
        with self.assertLogs("olymp", level="INFO") as captured:
            await self._run_with([frame], debug=False, wait=0.2)
        text = "\n".join(captured.output)
        self.assertIn("pair not found", text)
        self.assertNotIn(TOKEN, text)

    async def test_pairs_variant_is_sent_when_configured(self):
        _client, ws, _got = await self._run_with([], variant="pairs", wait=0.2)
        payloads = [json.loads(text)[0]["d"] for text in ws.sent if json.loads(text)[0]["e"] in (12, 280)]
        self.assertTrue(payloads)
        self.assertEqual(payloads[0], ["EURUSD"])

    async def test_invalid_request_logs_pair_and_retries(self):
        class ReplyWS(FakeWS):
            def __init__(self):
                super().__init__([])
                self.usdchf_tries = 0

            async def send(self, text):
                await super().send(text)
                frame = json.loads(text)[0]
                if frame.get("e") != 12:
                    return
                pair = frame["d"][0]["pair"]
                if pair != "USDCHF":
                    return
                self.usdchf_tries += 1
                if self.usdchf_tries == 1:
                    self.incoming.append(json.dumps([{
                        "e": 12, "t": 3, "uuid": frame["uuid"],
                        "err": [{"mess": "Invalid request", "code": "invalid_request"}],
                    }]))
                else:
                    self.incoming.append(json.dumps([{"e": 12, "t": 3, "uuid": frame["uuid"]}]))

        ws = ReplyWS()
        client = OlympClient(_cfg(), debug=False, tick_wait_s=1,
                             connect=lambda headers: FakeConn(ws))
        with self.assertLogs("olymp", level="INFO") as captured:
            task = asyncio.create_task(client.run())
            await asyncio.sleep(0.4)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        text = "\n".join(captured.output)
        self.assertIn("USDCHF event 12", text)
        self.assertIn("invalid_request", text)
        self.assertGreaterEqual(ws.usdchf_tries, 2)
        self.assertNotIn(TOKEN, text)

    async def test_volume_event_is_saved_and_ticks_are_counted_by_pair(self):
        incoming = [
            json.dumps([{"e": 1, "d": [{"p": "EURUSD", "q": 1.085, "t": T0}]}]),
            json.dumps([{"e": 283, "d": [{"p": "EURUSD", "t": T0, "v": 2}]}]),
            json.dumps([{"e": 11, "d": [{"pair": "EURUSD", "st": T0}]}]),
        ]
        extras = []
        ws = FakeWS(incoming)
        client = OlympClient(_cfg(), tick_wait_s=0.05, connect=lambda headers: FakeConn(ws))
        client.on_extra = lambda symbol, value, server_time: extras.append((symbol, value))
        with self.assertLogs("olymp", level="INFO") as captured:
            task = asyncio.create_task(client.run())
            await asyncio.sleep(0.15)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(client.pair_ticks["EURUSD"], 1)
        self.assertEqual(extras, [("EURUSD", 2.0)])
        self.assertEqual(client.unknown_events["11"], 0)
        self.assertEqual(client.unknown_events["283"], 0)
        self.assertIn("EURUSD 1", "\n".join(captured.output))

    async def test_pairs_are_split_across_connections(self):
        opened = []

        def connect(headers):
            ws = FakeWS([])
            opened.append(ws)
            return FakeConn(ws)

        cfg = _cfg()
        cfg.symbols = ["EURUSD", "USDCHF", "AUDCAD", "EURGBP"]
        client = OlympClient(cfg, tick_wait_s=1, connect=connect)
        task = asyncio.create_task(client.run())
        await asyncio.sleep(0.15)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(len(opened), 2)
        pairs = []
        for ws in opened:
            sent = [json.loads(text)[0] for text in ws.sent if json.loads(text)[0].get("e") == 12]
            pairs.append([frame["d"][0]["pair"] for frame in sent])
        self.assertEqual(pairs[0], ["EURUSD", "USDCHF"])
        self.assertEqual(pairs[1], ["AUDCAD", "EURGBP"])

    async def test_pair_rejected_alone_is_marked_unavailable(self):
        class RejectWS:
            def __init__(self):
                self.sent = []
                self.queue = asyncio.Queue()

            async def send(self, text):
                self.sent.append(text)
                frame = json.loads(text)[0]
                if frame.get("e") in (12, 280):
                    await self.queue.put(json.dumps([{
                        "e": frame["e"], "t": 3, "uuid": frame["uuid"],
                        "err": [{"mess": "Invalid request", "code": "invalid_request"}],
                    }]))

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await self.queue.get()

        ws = RejectWS()
        client = OlympClient(_cfg(), tick_wait_s=2, connect=lambda headers: FakeConn(ws),
                             symbols=["AUDCAD"])
        client.pairs_per = 1
        with self.assertLogs("olymp", level="INFO") as captured:
            task = asyncio.create_task(client.run())
            await asyncio.sleep(1.5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIn("AUDCAD", client._unavailable)
        self.assertIn("not available on this account", "\n".join(captured.output))

    async def test_binary_tick_frame_is_decoded(self):
        tick = json.dumps([{"e": 1, "d": [{"p": "USDCHF", "q": 0.9, "t": T0}]}]).encode()
        _client, _ws, got = await self._run_with([tick])
        self.assertEqual(got, [("USDCHF", 0.9)])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main()
