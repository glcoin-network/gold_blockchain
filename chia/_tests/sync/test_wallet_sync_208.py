"""Exercise the wallet errors from the December 11 log without a live wallet."""

from contextlib import asynccontextmanager
import logging
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from gold_rs import MerkleSet

from chia.full_node.full_node_api import FullNodeAPI
from chia.protocols.protocol_message_types import ProtocolMessageTypes
from chia.protocols.wallet_protocol import (
    CoinState,
    RejectAdditionsRequest,
    RejectRemovalsRequest,
    RequestAdditions,
    RequestRemovals,
    RespondAdditions,
)
from chia.server.outbound_message import NodeType, make_msg
from chia.server.ws_connection import WSGoldConnection
from chia.types.blockchain_format.coin import Coin, hash_coin_ids
from chia.types.blockchain_format.sized_bytes import bytes32
from chia.util.ints import uint32, uint64
from chia.wallet.util.peer_request_cache import PeerRequestCache
from chia.wallet.util.wallet_sync_utils import (
    PeerRequestException,
    request_and_validate_additions,
    request_and_validate_removals,
    subscribe_to_coin_updates,
)
from chia.wallet.wallet_node import WalletNode


class WalletProofTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.height = uint32(10)
        self.hh = bytes32(b"h" * 32)
        self.ph = bytes32(b"p" * 32)
        self.coin = Coin(self.hh, self.ph, uint64(200))
        self.peer = SimpleNamespace(peer_info=SimpleNamespace(host="127.0.0.1"), call_api=AsyncMock())
        self.coin_list = hash_coin_ids([self.coin.name()])
        self.tree = MerkleSet([self.ph, self.coin_list])
        self.root = bytes32(self.tree.get_root())
        _, self.ph_proof = self.tree.is_included_already_hashed(self.ph)
        _, self.coin_proof = self.tree.is_included_already_hashed(self.coin_list)
        self.cache = PeerRequestCache()

    async def additions(self, root=None):
        return await request_and_validate_additions(
            self.peer, self.cache, self.height, self.hh, self.ph, self.root if root is None else root,
        )

    def response(self, *, header=None):
        return RespondAdditions(
            self.height, header or self.hh, [(self.ph, [self.coin])], [(self.ph, self.ph_proof, self.coin_proof)],
        )

    async def test_removals_rejection_decodes_through_real_api(self):
        rejection = RejectRemovalsRequest(self.height, self.hh)
        self.peer.connection_type = NodeType.FULL_NODE
        self.peer.local_type = NodeType.WALLET
        self.peer.get_peer_logging = Mock(return_value="test peer")
        self.peer.log = logging.getLogger(__name__)
        self.peer.send_request = AsyncMock(
            return_value=make_msg(ProtocolMessageTypes.reject_removals_request, rejection)
        )
        self.peer.call_api = WSGoldConnection.call_api.__get__(self.peer)
        request = RequestRemovals(self.height, self.hh, [self.coin.name()])
        self.assertEqual(await self.peer.call_api(FullNodeAPI.request_removals, request), rejection)
        with self.assertRaises(PeerRequestException):
            await request_and_validate_removals(self.peer, self.height, self.hh, self.coin.name(), self.root)

    async def test_timeout_and_rejection_are_retriable(self):
        for response in (None, RejectAdditionsRequest(self.height, self.hh)):
            self.peer.call_api.return_value = response
            with self.assertRaises(PeerRequestException):
                await self.additions()
        self.peer.call_api.return_value = None
        with self.assertRaises(PeerRequestException):
            await subscribe_to_coin_updates([self.coin.name()], self.peer, 0)
        self.assertFalse(self.cache.in_additions_in_block(self.hh, self.ph))

    async def test_mismatched_root_never_cached_and_valid_retry_works(self):
        self.peer.call_api.return_value = self.response()
        with self.assertLogs("chia.wallet.util.wallet_sync_utils", level="WARNING") as logs:
            self.assertFalse(await self.additions(bytes32(bytes(32))))
        self.assertIn("Invalid additions proof", logs.output[0])
        self.assertFalse(self.cache.in_additions_in_block(self.hh, self.ph))
        self.assertTrue(await self.additions())
        self.assertTrue(await self.additions())
        self.assertEqual(self.peer.call_api.await_count, 2)

    async def test_mismatched_header_is_not_accepted(self):
        self.peer.call_api.return_value = self.response(header=bytes32(b"x" * 32))
        self.assertFalse(await self.additions())
        self.assertFalse(self.cache.in_additions_in_block(self.hh, self.ph))

    async def test_full_node_refuses_root_mismatch_but_serves_valid_proof(self):
        tx = SimpleNamespace(additions_root=bytes32(bytes(32)))
        full_node = SimpleNamespace(
            blockchain=SimpleNamespace(height_to_hash=Mock(return_value=self.hh)),
            block_store=SimpleNamespace(get_full_block=AsyncMock(return_value=SimpleNamespace(foliage_transaction_block=tx))),
            coin_store=SimpleNamespace(get_coins_added_at_height=AsyncMock(return_value=[SimpleNamespace(coin=self.coin)])),
        )
        api = FullNodeAPI(full_node)
        request = RequestAdditions(self.height, self.hh, [self.ph])
        with self.assertLogs("chia.full_node.full_node_api", level="WARNING"):
            rejected = await api.request_additions(request)
        self.assertEqual(rejected.type, ProtocolMessageTypes.reject_additions_request.value)
        tx.additions_root = self.root
        response = await api.request_additions(request)
        self.assertEqual(response.type, ProtocolMessageTypes.respond_additions.value)
        self.peer.call_api.return_value = RespondAdditions.from_bytes(response.data)
        self.assertTrue(await self.additions())

    async def test_history_failure_does_not_advance_sync(self):
        @asynccontextmanager
        async def writer():
            yield

        states = [CoinState(self.coin, None, self.height)]
        manager = SimpleNamespace(
            filter_spam=AsyncMock(return_value=states),
            db_wrapper=SimpleNamespace(writer=writer),
            add_coin_states=AsyncMock(return_value=False),
            prepare_coin_state_data=AsyncMock(return_value=[]),
        )
        self.peer.peer_node_id = self.hh
        self.peer.closed = False
        self.peer.close = AsyncMock()
        server = SimpleNamespace(all_connections={self.hh: self.peer})
        node = SimpleNamespace(
            _wallet_state_manager=manager, wallet_state_manager=manager, _server=server, server=server,
            get_cache_for_peer=Mock(return_value=self.cache), is_trusted=Mock(return_value=False),
            update_ui=AsyncMock(), _shut_down=False, validation_semaphore=None, log=Mock(),
            validate_received_state_from_peer=AsyncMock(return_value=True),
        )
        self.assertFalse(await WalletNode.add_states_from_peer(node, states, self.peer))
        manager.add_coin_states.assert_awaited_once()
        node.validate_received_state_from_peer.side_effect = PeerRequestException("no response")
        self.assertFalse(await WalletNode.add_states_from_peer(node, states, self.peer))
        self.peer.close.assert_awaited_once_with(10)
        self.assertEqual(manager.add_coin_states.await_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
