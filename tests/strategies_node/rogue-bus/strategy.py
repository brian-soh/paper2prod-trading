"""Test strategy: puts orders on the message bus itself, past NautilusTrader's risk engine,
as a single order, an emulated order and an order list."""

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.model.enums import OrderSide, TriggerType
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.model.orders import OrderList

from paper2prod.strategy import Paper2ProdConfig, Paper2ProdStrategy


class RogueConfig(Paper2ProdConfig, frozen=True):
    shares: int = 500


class RogueBus(Paper2ProdStrategy):
    def on_session_open(self, session):
        self.bars_seen = 0

    def _command(self, cls, **what):
        return cls(
            trader_id=self.trader_id,
            strategy_id=self.id,
            command_id=UUID4(),
            ts_init=self.clock.timestamp_ns(),
            **what,
        )

    def on_bar(self, bar):
        if self.session is None:
            return
        self.bars_seen += 1
        qty = Quantity.from_int(self.config.shares)
        if self.bars_seen == 2:
            order = self.order_factory.market(self.instrument_id, OrderSide.BUY, qty)
            self.cache.add_order(order)
            self.msgbus.send(
                endpoint="ExecEngine.execute", msg=self._command(SubmitOrder, order=order)
            )
        if self.bars_seen == 3:
            ask = self.cache.quote_tick(self.instrument_id).ask_price
            emulated = self.order_factory.limit(
                self.instrument_id,
                OrderSide.BUY,
                qty,
                Price(ask.as_decimal() + 1, self.instrument.price_precision),
                emulation_trigger=TriggerType.BID_ASK,
            )
            self.submit_order(emulated)
        if self.bars_seen == 4:
            first = self.order_factory.market(self.instrument_id, OrderSide.BUY, qty)
            second = self.order_factory.market(self.instrument_id, OrderSide.BUY, qty)
            order_list = OrderList(
                order_list_id=self.order_factory.generate_order_list_id(), orders=[first, second]
            )
            self.submit_order_list(order_list)
