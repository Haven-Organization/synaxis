#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2023 New Vector, Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
# Originally licensed under the Apache License, Version 2.0:
# <http://www.apache.org/licenses/LICENSE-2.0>.
#
# [This file includes modifications made by New Vector Limited]
#
#
import logging
from typing import TYPE_CHECKING, Mapping

from prometheus_client import Gauge

from synapse.api.constants import EduTypes
from synapse.api.errors import HttpResponseException
from synapse.events import EventBase
from synapse.federation.persistence import TransactionActions
from synapse.federation.units import Edu, Transaction, serialize_and_filter_pdus
from synapse.http.matrixfederationclient import federation_origin
from synapse.logging.opentracing import (
    extract_text_map,
    set_tag,
    start_active_span_follows_from,
    tags,
    whitelisted_homeserver,
)
from synapse.metrics import SERVER_NAME_LABEL
from synapse.module_api.callbacks.federation import FederatedEventDeliveryMethod
from synapse.types import JsonDict, get_domain_from_id
from synapse.util.json import json_decoder
from synapse.util.metrics import measure_func

if TYPE_CHECKING:
    import synapse.server

logger = logging.getLogger(__name__)
issue_8631_logger = logging.getLogger("synapse.8631_debug")

last_pdu_ts_metric = Gauge(
    "synapse_federation_last_sent_pdu_time",
    "The timestamp of the last PDU which was successfully sent to the given domain",
    labelnames=("destination_server_name", SERVER_NAME_LABEL),
)


class TransactionManager:
    """Helper class which handles building and sending transactions

    shared between PerDestinationQueue objects
    """

    def __init__(self, hs: "synapse.server.HomeServer"):
        self.server_name = hs.hostname  # nb must be called this for @measure_func
        self._hostnames = hs.hostnames
        self.clock = hs.get_clock()  # nb must be called this for @measure_func
        self._store = hs.get_datastores().main
        self._transaction_actions = TransactionActions(self._store)
        self._transport_layer = hs.get_federation_transport_client()
        self._federation_callbacks = hs.get_module_api_callbacks().federation

        self._federation_metrics_domains = (
            hs.config.federation.federation_metrics_domains
        )

        # Synaxis: the last transaction ID used by each of our names. Each name
        # numbers its transactions on its own, so that a server sharing rooms
        # with two of our names does not see one counter interleaved between
        # them. Like stock Synapse's starting point, an ID follows the clock
        # in milliseconds, which keeps IDs unique across restarts.
        self._last_txn_ids: dict[str, int] = {}

        self._is_shutdown = False

    def shutdown(self) -> None:
        self._is_shutdown = True
        self._transport_layer.shutdown()

    @measure_func("_send_new_transaction")
    async def send_new_transaction(
        self,
        destination: str,
        pdus: list[EventBase],
        edus: list[Edu],
    ) -> None:
        """
        Args:
            destination: The destination to send to (e.g. 'example.org')
            pdus: In-order list of PDUs to send
            edus: List of EDUs to send

        Synaxis: a transaction has a single origin, and remote servers reject EDUs
        whose origin is not the domain of the user they concern. So the PDUs and
        EDUs are sent as one transaction per origin (which of our server names
        they belong to), one after another; with a single origin, as one
        transaction exactly as in stock Synapse. PDUs keep their order: the
        batch is cut wherever the origin changes. If any transaction fails, the
        exception propagates and the caller retries the whole batch; the remote
        recognises what it already has.
        """
        batches = self._split_by_origin(pdus, edus)
        for origin, batch_pdus, batch_edus in batches:
            await self._send_new_transaction_as(
                origin, destination, batch_pdus, batch_edus
            )

    def _origin_of(self, server_name: str) -> str:
        return server_name if server_name in self._hostnames else self.server_name

    def _split_by_origin(
        self, pdus: list[EventBase], edus: list[Edu]
    ) -> list[tuple[str, list[EventBase], list[Edu]]]:
        """Synaxis: split a batch into per-origin transactions (see above)."""
        if len(self._hostnames) == 1:
            return [(self.server_name, pdus, edus)]

        batches: list[tuple[str, list[EventBase], list[Edu]]] = []
        for pdu in pdus:
            # Our own events go as their sender's name; events of remote senders
            # that we relay (e.g. third-party invite exchanges) as the name
            # recorded for them, else the primary.
            sender_server_name = get_domain_from_id(pdu.sender)
            if sender_server_name not in self._hostnames:
                sender_server_name = (
                    pdu.internal_metadata.get_send_on_behalf_of() or self.server_name
                )
            origin = self._origin_of(sender_server_name)
            if batches and batches[-1][0] == origin:
                batches[-1][1].append(pdu)
            else:
                batches.append((origin, [pdu], []))
        for edu in edus:
            origin = self._origin_of(edu.origin)
            for batch in batches:
                if batch[0] == origin:
                    batch[2].append(edu)
                    break
            else:
                batches.append((origin, [], [edu]))
        return batches

    async def _send_new_transaction_as(
        self,
        origin: str,
        destination: str,
        pdus: list[EventBase],
        edus: list[Edu],
    ) -> None:
        """Send one transaction as `origin` (one of our server names)."""

        if self._is_shutdown:
            logger.warning(
                "TransactionManager has been shutdown, not sending transaction"
            )
            return

        # Make a transaction-sending opentracing span. This span follows on from
        # all the edus in that transaction. This needs to be done since there is
        # no active span here, so if the edus were not received by the remote the
        # span would have no causality and it would be forgotten.

        span_contexts = []
        keep_destination = whitelisted_homeserver(destination)

        for edu in edus:
            context = edu.get_context()
            if context:
                span_contexts.append(extract_text_map(json_decoder.decode(context)))
            if keep_destination:
                edu.strip_context()

        with start_active_span_follows_from("send_transaction", span_contexts):
            logger.debug("TX [%s] _attempt_new_transaction", destination)

            txn_id_int = max(
                int(self.clock.time_msec()), self._last_txn_ids.get(origin, 0) + 1
            )
            self._last_txn_ids[origin] = txn_id_int
            txn_id = str(txn_id_int)

            logger.debug(
                "TX [%s] {%s} Attempting new transaction (pdus: %d, edus: %d)",
                destination,
                txn_id,
                len(pdus),
                len(edus),
            )

            transaction = Transaction(
                origin_server_ts=int(self.clock.time_msec()),
                transaction_id=txn_id,
                origin=origin,
                destination=destination,
                pdus=serialize_and_filter_pdus(pdus),
                edus=[edu.get_dict() for edu in edus],
            )

            logger.info(
                "TX [%s] {%s} Sending transaction [%s], (PDUs: %d, EDUs: %d)",
                destination,
                txn_id,
                transaction.transaction_id,
                len(pdus),
                len(edus),
            )
            if issue_8631_logger.isEnabledFor(logging.DEBUG):
                DEVICE_UPDATE_EDUS = {
                    EduTypes.DEVICE_LIST_UPDATE,
                    EduTypes.SIGNING_KEY_UPDATE,
                }
                device_list_updates = [
                    edu.content for edu in edus if edu.edu_type in DEVICE_UPDATE_EDUS
                ]
                if device_list_updates:
                    issue_8631_logger.debug(
                        "about to send txn [%s] including device list updates: %s",
                        transaction.transaction_id,
                        device_list_updates,
                    )

            # Actually send the transaction

            # FIXME (erikj): This is a bit of a hack to make the Pdu age
            # keys work
            # FIXME (richardv): I also believe it no longer works. We (now?) store
            #  "age_ts" in "unsigned" rather than at the top level. See
            #  https://github.com/matrix-org/synapse/issues/8429.
            def json_data_cb() -> JsonDict:
                data = transaction.get_dict()
                now = int(self.clock.time_msec())
                if "pdus" in data:
                    for p in data["pdus"]:
                        if "age_ts" in p:
                            unsigned = p.setdefault("unsigned", {})
                            unsigned["age"] = now - int(p["age_ts"])
                            del p["age_ts"]
                return data

            try:
                with federation_origin(origin):
                    response = await self._transport_layer.send_transaction(
                        transaction, json_data_cb
                    )
            except HttpResponseException as e:
                code = e.code

                set_tag(tags.ERROR, True)

                logger.info("TX [%s] {%s} got %d response", destination, txn_id, code)
                raise

            logger.info("TX [%s] {%s} got 200 response", destination, txn_id)

            pdu_responses = response.get("pdus", {})
            if not isinstance(pdu_responses, Mapping):
                logger.warning(
                    "TX [%s] {%s} Remote returned invalid type for `pdus`",
                    destination,
                    txn_id,
                )
            else:
                for event_id, pdu_response in pdu_responses.items():
                    if not isinstance(pdu_response, Mapping) or "error" in pdu_response:
                        logger.warning(
                            "TX [%s] {%s} Remote returned error for %s: %s",
                            destination,
                            txn_id,
                            event_id,
                            pdu_response,
                        )

                # If modules have requested to be notified about delivered events,
                # build and send that notification.
                if self._federation_callbacks.interested_in_events_delivered_over_federation():
                    # A PDU is considered acknowledged when the remote echoes the event_id back to
                    # us, without an error in the PDU response dict.
                    acknowledged_pdu_ids = {
                        event_id
                        for event_id, pdu_response in response.get("pdus", {}).items()
                        if isinstance(pdu_response, Mapping)
                        and "error" not in pdu_response
                    }
                    await self._federation_callbacks.notify_on_event_delivered_over_federation(
                        destination,
                        [p for p in pdus if p.event_id in acknowledged_pdu_ids],
                        FederatedEventDeliveryMethod.SEND,
                    )

            if pdus and destination in self._federation_metrics_domains:
                last_pdu = pdus[-1]
                last_pdu_ts_metric.labels(
                    destination_server_name=destination,
                    **{SERVER_NAME_LABEL: self.server_name},
                ).set(last_pdu.origin_server_ts / 1000)
