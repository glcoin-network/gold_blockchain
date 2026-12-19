"""Overflow candidates may arrive before or after their target slot starts."""
from __future__ import annotations

import asyncio
import dataclasses
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gold_rs import AugSchemeMPL

from chia._tests.timelord import test_iteration_consistency as fixtures
from chia.server.outbound_message import NodeType
from chia.timelord.timelord import Timelord
from chia.timelord.timelord_api import TimelordAPI
from chia.timelord.types import Chain, IterationType
from chia.util.ints import uint64, uint128
from chia.util.lru_cache import LRUCache


class OverflowSchedulingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = fixtures.TimelordAccountingTest()
        self.fixture.setUp()
        self.timelord = self.fixture.timelord
        self.timelord.lock = asyncio.Lock()
        self.timelord.bluebox_mode = False
        self.timelord.unfinished_blocks = []
        self.timelord.overflow_blocks = []
        self.timelord.iters_to_submit = {chain: [] for chain in list(Chain)[:3]}
        self.timelord.iters_submitted = {chain: [] for chain in list(Chain)[:3]}
        self.timelord.iteration_to_proof_type = {}
        self.timelord.total_unfinished = 0
        self.timelord.candidate_coefficients = LRUCache(100)
        self.timelord.chain_type_to_stream = {}
        self.peer = SimpleNamespace(
            closed=False, is_outbound=True, connection_type=NodeType.FULL_NODE,
            peer_info=SimpleNamespace(host="127.0.0.1"),
        )
        self.api = TimelordAPI(self.timelord)
        proof = patch("chia.timelord.iters_from_block.verify_and_get_quality_string", return_value=fixtures.QUALITY)
        proof.start()
        self.addCleanup(proof.stop)

    def enter_target_slot(self):
        self.fixture.state.total_iters = uint128(self.fixture.state.sub_slot_iters)
        self.fixture.state.last_ip = uint64(0)

    async def reset(self, **kwargs):
        await Timelord._reset_chains(self.timelord, **kwargs)

    async def test_future_overflow_waits(self):
        candidate, _ = self.fixture.candidate(overflow=True)
        await self.api.new_unfinished_block_timelord(bytes(candidate), self.peer)
        self.assertEqual(self.timelord.overflow_blocks, [candidate])
        self.assertEqual(self.timelord.unfinished_blocks, [])
        self.assertFalse(any(self.timelord.iters_to_submit.values()))

    async def test_overflow_received_in_target_slot_schedules_immediately(self):
        candidate, ip = self.fixture.candidate(overflow=True)
        self.enter_target_slot()
        await self.api.new_unfinished_block_timelord(bytes(candidate), self.peer)
        self.assertEqual(self.timelord.overflow_blocks, [])
        self.assertEqual(self.timelord.unfinished_blocks, [candidate])
        for chain in list(Chain)[:3]:
            self.assertIn(ip, self.timelord.iters_to_submit[chain])
        self.assertEqual(self.timelord.iteration_to_proof_type[ip], IterationType.INFUSION_POINT)

    async def test_current_slot_overflow_publishes_infusion(self):
        candidate, ip = self.fixture.candidate(overflow=True)
        self.enter_target_slot()
        await self.api.new_unfinished_block_timelord(bytes(candidate), self.peer)
        self.assertEqual(self.timelord.unfinished_blocks, [candidate])
        await self.fixture.submit_proofs(candidate, ip)
        self.timelord._server.send_to_all.assert_awaited_once()
        self.assertEqual(self.timelord.new_peak.reward_chain_block.total_iters, candidate.reward_chain_block.total_iters)

    async def test_old_slot_overflow_is_not_retained(self):
        candidate, _ = self.fixture.candidate(overflow=True)
        self.fixture.state.total_iters = uint128(2 * self.fixture.state.sub_slot_iters)
        self.fixture.state.last_ip = uint64(0)
        await self.api.new_unfinished_block_timelord(bytes(candidate), self.peer)
        self.assertEqual(self.timelord.overflow_blocks, [])
        self.assertEqual(self.timelord.unfinished_blocks, [])

    async def test_mismatched_signed_iterations_are_not_retained(self):
        candidate, _ = self.fixture.candidate(overflow=True, offset=1)
        await self.api.new_unfinished_block_timelord(bytes(candidate), self.peer)
        self.assertEqual(self.timelord.overflow_blocks, [])
        self.assertEqual(self.timelord.unfinished_blocks, [])

    async def test_duplicate_future_overflow_has_one_entry(self):
        candidate, _ = self.fixture.candidate(overflow=True)
        await self.api.new_unfinished_block_timelord(bytes(candidate), self.peer)
        await self.api.new_unfinished_block_timelord(bytes(candidate), self.peer)
        self.assertEqual(self.timelord.overflow_blocks, [candidate])

    async def test_reset_preserves_future_overflow(self):
        candidate, _ = self.fixture.candidate(overflow=True)
        self.timelord.overflow_blocks = [candidate]
        await self.reset()
        self.assertEqual(self.timelord.overflow_blocks, [candidate])
        self.assertEqual(self.timelord.unfinished_blocks, [])

    async def test_reset_promotes_overflow_once(self):
        candidate, ip = self.fixture.candidate(overflow=True)
        self.timelord.overflow_blocks = [candidate]
        self.enter_target_slot()
        await self.reset()
        self.assertEqual(self.timelord.unfinished_blocks, [candidate])
        self.assertEqual(self.timelord.overflow_blocks, [])
        self.assertEqual(self.timelord.total_unfinished, 1)
        await self.reset()
        self.assertEqual(self.timelord.unfinished_blocks, [candidate])
        self.assertEqual(self.timelord.total_unfinished, 1)
        self.assertEqual(self.timelord.iters_to_submit[Chain.REWARD_CHAIN].count(ip), 1)

    async def test_reset_removes_expired_overflow_before_proof_checks(self):
        candidate, _ = self.fixture.candidate(overflow=True)
        self.timelord.overflow_blocks = [candidate]
        self.fixture.state.total_iters = uint128(2 * self.fixture.state.sub_slot_iters)
        self.fixture.state.last_ip = uint64(0)
        with patch.object(
            self.timelord, "_can_infuse_unfinished_block", wraps=self.timelord._can_infuse_unfinished_block
        ) as check:
            await self.reset()
        check.assert_not_called()
        self.assertEqual(self.timelord.overflow_blocks, [])
        self.assertEqual(self.timelord.unfinished_blocks, [])

    async def test_reset_deduplicates_candidate_across_queues(self):
        candidate, _ = self.fixture.candidate(overflow=True)
        self.enter_target_slot()
        self.timelord.overflow_blocks = [candidate]
        self.timelord.unfinished_blocks = [candidate]
        await self.reset()
        self.assertEqual(self.timelord.overflow_blocks, [])
        self.assertEqual(self.timelord.unfinished_blocks, [candidate])

    async def test_distinct_candidates_at_same_iteration_survive_reset(self):
        first, ip = self.fixture.candidate()
        reward = first.reward_chain_block.replace(
            reward_chain_sp_signature=AugSchemeMPL.sign(fixtures.SK, b"alternate-candidate")
        )
        second = dataclasses.replace(first, reward_chain_block=reward)
        self.timelord.unfinished_blocks = [first, second]
        await self.reset()
        self.assertEqual(self.timelord.unfinished_blocks, [first, second])
        relative_ip = uint64(ip - self.fixture.state.last_ip)
        self.assertEqual(self.timelord.iters_to_submit[Chain.REWARD_CHAIN].count(relative_ip), 1)

    async def test_reset_for_end_of_slot_keeps_future_overflow(self):
        candidate, _ = self.fixture.candidate(overflow=True)
        self.timelord.overflow_blocks = [candidate]
        await self.reset(only_eos=True)
        self.assertEqual(self.timelord.overflow_blocks, [candidate])
        self.assertEqual(self.timelord.unfinished_blocks, [])


if __name__ == "__main__":
    unittest.main()
