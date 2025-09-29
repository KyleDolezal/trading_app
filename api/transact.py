import logging
logger = logging.getLogger(__name__)
from api.api_base import ApiBase
import time
from api.order_status import OrderStatus
from datetime import datetime
import os

class TransactClient(ApiBase):
    def __init__(self, target_symbol):
        super().__init__()
        self.target_symbol = target_symbol
        self.order_status = OrderStatus()
        self.stop_value = float(os.getenv('STOP_VALUE', .2))
        self.limit_value = float(os.getenv('LIMIT_VALUE', .02))
    
    def _transact(self, json, order_id_to_update=None):
        order = None
        if order_id_to_update != None:
            res = self.cancel(order_id_to_update)
            if res.status_code == 400:
                logger.info('Original order already filled')
                return

        order = self.client.order_place(self.account_number, json)
        if order.status_code != 201:
            logger.error("Error with order: {}".format(order.headers))
            logger.error(self.order_status.get_order_id(order))
            logger.error(json)
            time.sleep(15)
            raise Exception('Order error')
        return order
    
    def cancel(self, order_id):
        return self.client.order_cancel(self.account_number, order_id)
    
    def buy(self, quantity, bounds_value, order_id_to_update=None):
        buy_price = round(bounds_value, 2)
        sell_price = round(buy_price + self.limit_value, 2)
        stop_price = round(sell_price - self.stop_value, 2)
        
        request_body_json = { "orderStrategyType": "TRIGGER",
            "orderType": "MARKET",
            "session": "NORMAL",
            "duration": "DAY",
            "orderLegCollection": [
                {
                "instruction": "BUY",
                "quantity": quantity,
                "instrument": {
                    "symbol": self.target_symbol,
                    "assetType": "EQUITY"
                }
                }
            ],
            "childOrderStrategies": [
                {
                "orderType": "LIMIT",
                "orderStrategyType": "TRIGGER",
                "price": sell_price,
                "session": "NORMAL",
                "duration": "DAY",
                "orderLegCollection": [
                    {
                    "instruction": "SELL",
                    "quantity": 1,
                    "instrument": {
                        "symbol": self.target_symbol,
                        "assetType": "EQUITY"
                    }
                    }
                ],
                "childOrderStrategies": [
                    {
                    "orderType": "MARKET",
                    "session": "NORMAL",
                    "duration": "DAY",
                    "orderStrategyType": "SINGLE",
                    "orderLegCollection": [
                        {
                        "instruction": "SELL",
                        "quantity": (quantity - 1),
                        "instrument": {
                            "symbol": self.target_symbol,
                            "assetType": "EQUITY"
                        }
                        }
                    ]}
                ]
            }]            
        }

        return self._transact(request_body_json, order_id_to_update=order_id_to_update)
    

    def sell(self, quantity, mode, bounds_value=0):
        bounds_value = round(bounds_value, 2)
        request_body_json = {}
        if bounds_value == 0 or mode == 'market':
            request_body_json = {
                "orderType": 'MARKET',
                "session": "NORMAL",
                "duration": "DAY",
                "orderStrategyType": "SINGLE",
                "orderLegCollection": [
                    {"instruction": "SELL",
                    "quantity": quantity,
                    "instrument": {
                        "symbol": self.target_symbol,
                        "assetType": "EQUITY"
                    }
                    }
                ]
            }
        else:
            stop_price = round(bounds_value - self.stop_value, 2)

            request_body_json = {
                "orderStrategyType": "OCO",
                "childOrderStrategies": [
                    {
                        "orderType": "LIMIT",
                        "session": "NORMAL",
                        "price": bounds_value,
                        "duration": "DAY",
                        "orderStrategyType": "SINGLE",
                        "orderLegCollection": [
                            {
                                "instruction": "SELL",
                                "quantity": quantity,
                                "instrument": {
                                    "symbol": self.target_symbol,
                                    "assetType": "EQUITY"
                                }
                            }
                        ]
                    },
                    {
                        "orderType": "STOP",
                        "session": "NORMAL",
                        "stopPrice": stop_price,
                        "duration": "DAY",
                        "orderStrategyType": "SINGLE",
                        "orderLegCollection": [
                            {
                                "instruction": "SELL",
                                "quantity": quantity,
                                "instrument": {
                                    "symbol": self.target_symbol,
                                    "assetType": "EQUITY"
                                }
                            }
                        ]
                    }
                ]
            }

        return self._transact(request_body_json)
        