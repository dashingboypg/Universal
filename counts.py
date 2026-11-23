import json
import os

bots = {
    "DhavalSNXX": "/home/ec2-user/delta-bot/DhavalSNXX/DhavalSNXX_state.json",
    "DevenSNXX": "/home/ec2-user/delta-bot/universal-state/DevenSNXX_SNXXBUSD.json",
    "BhavuSNXX": "/home/ec2-user/delta-bot/universal-state/BhavuSNXX_SNXXBUSD.json",
    "SKSNXX": "/home/ec2-user/delta-bot/universal-state/SKSNXX_SNXXBUSD.json"
}

PROFIT_PER_BUY_INR = 0.8

grand_buy = 0
grand_sell = 0
grand_total = 0
grand_profit = 0.0

print("\n========== SNXX ORDER STATISTICS ==========\n")

for name, path in bots.items():
    print(f"\nBOT: {name}")
    print("-" * 40)

    if not os.path.isfile(path):
        print("ERROR: State file not found:", path)
        continue

    try:
        with open(path) as f:
            data = json.load(f)

        orders = data.get("orders", {})
        terminal = [
            x for x in orders.values()
            if x.get("processed_terminal")
        ]

        buy = sum(x.get("side") == "buy" for x in terminal)
        sell = sum(x.get("side") == "sell" for x in terminal)
        total = len(terminal)
        profit = buy * PROFIT_PER_BUY_INR

        print(f"BUY ORDERS:  {buy:,}")
        print(f"SELL ORDERS: {sell:,}")
        print(f"TOTAL:       {total:,}")
        print(f"PROFIT:      ₹{profit:,.2f}")

        grand_buy += buy
        grand_sell += sell
        grand_total += total
        grand_profit += profit

    except Exception as e:
        print(f"ERROR: {e}")

print("\n========== COMBINED TOTAL ==========")
print(f"BUY ORDERS:  {grand_buy:,}")
print(f"SELL ORDERS: {grand_sell:,}")
print(f"TOTAL:       {grand_total:,}")
print(f"PROFIT:      ₹{grand_profit:,.2f}")
print("====================================")
