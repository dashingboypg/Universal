import json
import os

bots = {
    "DhavalSNXX": "/home/ec2-user/delta-bot/DhavalSNXX/DhavalSNXX_state.json",
    "DevenSNXX": "/home/ec2-user/delta-bot/universal-state/DevenSNXX_SNXXBUSD.json",
    "BhavuSNXX": "/home/ec2-user/delta-bot/universal-state/BhavuSNXX_SNXXBUSD.json",
    "SKSNXX": "/home/ec2-user/delta-bot/universal-state/SKSNXX_SNXXBUSD.json"
}

grand_buy = 0
grand_sell = 0
grand_total = 0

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

        print(f"BUY ORDERS:  {buy:,}")
        print(f"SELL ORDERS: {sell:,}")
        print(f"TOTAL:       {total:,}")

        grand_buy += buy
        grand_sell += sell
        grand_total += total

    except Exception as e:
        print(f"ERROR: {e}")

print("\n========== COMBINED TOTAL ==========")
print(f"BUY ORDERS:  {grand_buy:,}")
print(f"SELL ORDERS: {grand_sell:,}")
print(f"TOTAL:       {grand_total:,}")
print("====================================")
