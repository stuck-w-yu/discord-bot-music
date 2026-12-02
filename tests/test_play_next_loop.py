"""Checks play_next_internal advances by loop, never by recursion.

Run: python tests/test_play_next_loop.py
"""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cogs.music import Music, MAX_CONSECUTIVE_SKIPS


class FakeMusic:
    calls = 0
    result = False

    async def _play_next_once(self, guild_id, vc, ctx=None):
        FakeMusic.calls += 1
        return FakeMusic.result


async def run(result: bool) -> int:
    FakeMusic.calls = 0
    FakeMusic.result = result
    await Music.play_next_internal(FakeMusic(), 1, object(), None)
    return FakeMusic.calls


assert asyncio.run(run(True)) == 1, "must stop after a successful play"
assert asyncio.run(run(False)) == MAX_CONSECUTIVE_SKIPS, "must cap consecutive skips"
print("ok: loop, no recursion")
