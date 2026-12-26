import sys
sys.path.insert(0, "/home/fleet/.hermes/bot")

import src.real_price_tracker as rpt

r = rpt.get_real_rate("chutes", "deepseek-ai/DeepSeek-V4-Flash-0731-TEE")
print("chutes model-scoped real rate:", r)

r2 = rpt.get_real_rate("chutes")
print("chutes provider-level real rate:", r2)