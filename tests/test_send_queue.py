import asyncio
from unittest import IsolatedAsyncioTestCase
from group_chat.napcat import OneBot


class SendQueue(IsolatedAsyncioTestCase):
    async def test_all_senders_wait_one_second_after_receipt(self):
        bot = OneBot(None)
        loop = asyncio.get_running_loop()
        started = {}
        finished = {}
        first = asyncio.Event()
        ack = asyncio.Event()

        async def request(action, index):
            started[index] = loop.time()
            if index == 1:
                first.set()
                await ack.wait()
            finished[index] = loop.time()
            return index

        bot._request = request
        a = asyncio.create_task(bot.call("send_group_msg", 1))
        await first.wait()
        b = asyncio.create_task(bot.call("send_msg", 2))
        c = asyncio.create_task(bot.call("send_group_msg", 3))
        self.assertEqual(await bot.call("get_image", 4), 4)
        self.assertNotIn(2, started)
        ack.set()
        self.assertEqual(await asyncio.gather(a, b, c), [1, 2, 3])
        self.assertGreaterEqual(started[2] - finished[1], 1)
        self.assertGreaterEqual(started[3] - finished[2], 1)
