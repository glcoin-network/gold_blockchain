"""Farming request batching and timeout recovery regressions."""

from decimal import Decimal
import logging
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from gold_rs import AugSchemeMPL

from chia.consensus.default_constants import DEFAULT_CONSTANTS
from chia.farmer.farmer_api import FarmerAPI
from chia.full_node.full_node_api import FullNodeAPI
from chia.protocols import farmer_protocol, harvester_protocol
from chia.server.outbound_message import NodeType
from chia.util.hash import std_hash
from chia.util.ints import uint8, uint32, uint64


class FarmingRequestTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_node_batches_keys_and_preserves_wire_order(self):
        first = AugSchemeMPL.key_gen(b"a" * 32).get_g1()
        second = AugSchemeMPL.key_gen(b"b" * 32).get_g1()
        blockchain = SimpleNamespace(
            get_farmer_staking_coefficients=AsyncMock(
                return_value=[Decimal("0.8"), Decimal(20), Decimal("0.8")]
            ),
        )
        api = FullNodeAPI.__new__(FullNodeAPI)
        api.full_node = SimpleNamespace(blockchain=blockchain)
        api.log = logging.getLogger(__name__)
        request = farmer_protocol.RequestStakings([first, second, first], uint32(123), None)
        message = await api.request_stakings(request)
        self.assertEqual(
            farmer_protocol.FarmerStakings.from_bytes(message.data).stakings,
            [(first, "0.8"), (second, "20"), (first, "0.8")],
        )
        blockchain.get_farmer_staking_coefficients.assert_awaited_once_with(request.public_keys, request.height)

    async def test_staking_timeout_allows_later_signage_point_dispatch(self):
        pk = AugSchemeMPL.key_gen(b"c" * 32).get_g1()
        farmer = SimpleNamespace(
            sps={}, pool_state={}, get_public_keys=lambda: [pk], constants=DEFAULT_CONSTANTS,
            log=logging.getLogger(__name__), server=SimpleNamespace(send_to_all=AsyncMock()),
            cache_add_time={}, check_missing_signage_points=Mock(return_value=0), state_changed=Mock(),
        )
        api = FarmerAPI(farmer)
        sp = farmer_protocol.NewSignagePoint(
            std_hash(b"challenge"), std_hash(b"cc"), std_hash(b"rc"), uint64(1),
            uint64(2**20), uint8(1), uint32(100),
        )
        reply = farmer_protocol.FarmerStakings([(pk, "0.8")])
        peer = SimpleNamespace(call_api=AsyncMock(side_effect=[None, reply]))
        await api.new_signage_point(sp, peer)
        self.assertNotIn(sp.challenge_chain_sp, farmer.sps)
        farmer.server.send_to_all.assert_not_awaited()
        await api.new_signage_point(sp, peer)
        farmer.server.send_to_all.assert_awaited_once()
        messages, target = farmer.server.send_to_all.await_args.args
        self.assertEqual(target, NodeType.HARVESTER)
        self.assertEqual(
            harvester_protocol.NewSignagePointHarvester.from_bytes(messages[0].data).stakings, reply.stakings
        )
        await api.new_signage_point(sp, peer)
        self.assertEqual(peer.call_api.await_count, 2)

