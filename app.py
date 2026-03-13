from dotenv import load_dotenv
from orchestrate import Orchestrator
from handle_exit import handle_exit
from transaction_trigger import TransactionTrigger
from inverse_transaction_trigger import InverseTransactionTrigger
from api.equity_quote import EquityClient
import logging
import os
import threading
logger = logging.getLogger(__name__)
from datetime import datetime
from polygon import WebSocketClient
from polygon.websocket.models import WebSocketMessage, Feed, Market
from typing import List
from pg_adapter import PG_Adapter
from api.currency_quote import CurrencyClient
import datetime
import time
from api.index_quote import IndexClient

class App:
    def __init__(self):
        logging.basicConfig(filename='logs/app.log', level=logging.INFO, format='%(asctime)s %(levelname)-8s %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
        print("Welcome to the trading app. Hit \'q\' to quit.")
        load_dotenv()

        today829am = datetime.datetime.now().replace(hour=10, minute=58, second=50, microsecond=0)
        while datetime.datetime.now() < today829am:
            pass

        self.equity_client = EquityClient(logger = logger)
        time.sleep(2)

        symbols = [os.getenv('TARGET_SYMBOL'), os.getenv('INVERSE_TARGET_SYMBOL')]

        pg_adapter = PG_Adapter()
        
        self.currency_client = CurrencyClient(logger = logger)

        self.transaction_trigger = TransactionTrigger(logger = logger, currency_client = self.currency_client, target_symbol = os.getenv('TARGET_SYMBOL'), equity_client = self.equity_client)
        self.orchestrator = Orchestrator(os.getenv('TARGET_SYMBOL'), self.transaction_trigger, symbols, pg_adapter, logger = logger, equity_client = self.equity_client)
        # self.inverse_transaction_trigger = InverseTransactionTrigger(logger = logger, currency_client = self.currency_client, target_symbol = os.getenv('INVERSE_TARGET_SYMBOL'), equity_client = self.equity_client)

        # self.inverse_orchestrator = Orchestrator(os.getenv('INVERSE_TARGET_SYMBOL'), self.inverse_transaction_trigger, symbols, pg_adapter, logger = logger, equity_client = self.equity_client)



    def orchestrate(self):
        try:
            while True:
                action = self.orchestrator.orchestrate() 
        except Exception as e:
            logging.error(e)


    def inverse_orchestrate(self):
        pass
        # try:
        #     while True:
        #         action = self.inverse_orchestrator.orchestrate()
        # except Exception as e:
        #     logging.error(e)

def main():
    app = App()

    thread_orch = threading.Thread(target=app.orchestrate)
    # thread_inverse = threading.Thread(target=app.inverse_orchestrate)

    thread_orch.start()
    # thread_inverse.start()

    thread_orch.join()
    # thread_inverse.join()

if __name__ == "__main__":
    main()
