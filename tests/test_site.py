"""The Pirten page is read on request, from whichever window has it open."""
import asyncio

import pytest

from seam.desktop import Broker


class Window:
    def __init__(self, broker, text):
        self.broker, self.text = broker, text

    def __hash__(self):
        return id(self)

    async def send_json(self, row):
        assert row["type"] == "site"
        reply = dict(type="site_text", request=row["request"])
        if self.text:
            reply.update(url="https://free.pirten.com/usage", title="用量", text=self.text)
        await self.broker.dispatch(self, reply)


def read(tmp_path, *pages):
    async def run():
        broker = Broker(tmp_path)
        broker.clients = {Window(broker, page): set() for page in pages}
        try:
            return await broker.read_site()
        finally:
            assert broker.site_reads == {}
    return asyncio.run(run())


def test_reads_the_window_that_has_the_page_and_hides_keys(tmp_path):
    key = "sk-" + "a1B2c3D4" * 6
    row = read(tmp_path, "", "通过率 97.5%\n" + key)
    assert row["text"].startswith("通过率 97.5%") and key not in row["text"]


def test_says_so_when_no_window_has_it(tmp_path):
    with pytest.raises(ValueError, match="Pirten"):
        read(tmp_path, "")
