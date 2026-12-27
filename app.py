import datetime
import logging
import os
import sys
import threading
import time

logger = logging.getLogger(__name__)


class App:
    def __init__(self):
        # Keep live broker, streaming and database dependencies out of simulation.
        from dotenv import load_dotenv
        from api.currency_quote import CurrencyClient
        from api.equity_quote import EquityClient
        from inverse_transaction_trigger import InverseTransactionTrigger
        from orchestrate import Orchestrator
        from pg_adapter import PG_Adapter
        from transaction_trigger import TransactionTrigger

        logging.basicConfig(filename='logs/app.log', level=logging.INFO, format='%(asctime)s %(levelname)-8s %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
        print("Welcome to the trading app. Hit \'q\' to quit.")
        load_dotenv()

        today831am = datetime.datetime.now().replace(hour=8, minute=31, second=0, microsecond=0)
        while datetime.datetime.now() < today831am:
            pass

        self.equity_client = EquityClient(logger = logger)
        time.sleep(90)

        symbols = [os.getenv('TARGET_SYMBOL'), os.getenv('INVERSE_TARGET_SYMBOL')]

        pg_adapter = PG_Adapter()
        
        self.currency_client = CurrencyClient(logger = logger)

        self.transaction_trigger = TransactionTrigger(logger = logger, currency_client = self.currency_client, target_symbol = os.getenv('TARGET_SYMBOL'), equity_client = self.equity_client)
        self.orchestrator = Orchestrator(os.getenv('TARGET_SYMBOL'), self.transaction_trigger, symbols, pg_adapter, logger = logger, equity_client = self.equity_client)

        self.inverse_transaction_trigger = InverseTransactionTrigger(logger = logger, currency_client = self.currency_client, target_symbol = os.getenv('INVERSE_TARGET_SYMBOL'), equity_client = self.equity_client)

        self.inverse_orchestrator = Orchestrator(os.getenv('INVERSE_TARGET_SYMBOL'), self.inverse_transaction_trigger, symbols, pg_adapter, logger = logger, equity_client = self.equity_client)



    def orchestrate(self):
        try:
            while True:
                action = self.orchestrator.orchestrate() 
                if action != 'hold':
                    self.inverse_orchestrator.account_status.update_positions()
                    self.inverse_orchestrator._prepare_next_transaction()
        except Exception as e:
            logging.error(e)


    def inverse_orchestrate(self):
        try:
            while True:
                action = self.inverse_orchestrator.orchestrate()
                if action != 'hold':
                    self.orchestrator.account_status.update_positions()
                    self.orchestrator._prepare_next_transaction()
        except Exception as e:
            logging.error(e)

def main():
    app = App()

    thread_orch = threading.Thread(target=app.orchestrate)
    thread_inverse = threading.Thread(target=app.inverse_orchestrate)

    thread_orch.start()
    thread_inverse.start()

    thread_orch.join()
    thread_inverse.join()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        if sys.argv[1] not in ("trend", "tqqq"):
            sys.exit("Use python app.py trend --help for the TQQQ strategy.")
        from trend.cli import main as trend_main
        trend_main(sys.argv[2:])
    else:
        from dotenv import dotenv_values
        from pathlib import Path

        if "TRADING_MODE" in os.environ or "TRADING_MODE" in dotenv_values(
                Path(__file__).with_name(".env")):
            sys.exit("Trading mode configured. Use python app.py trend --help.")
        main()
