"""Temp helper: print empirical control-law values for doc sync."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).parent))
import compression_growth_governor as g

CTX = 200000
print("MIN_THRESHOLD@200000 =", round(g.MINIMUM_CONTEXT_LENGTH / CTX, 3))
print("FALLBACK =", g.FALLBACK_THRESHOLD, "MAX =", g.MAX_THRESHOLD, "K =", g.K_SENSITIVITY)
for gr in (200, 681, 1800, 5000, 10000):
    print(f"g={gr:>6}  thr={g.compute_threshold(float(gr), CTX):.4f}")
print("price nudge @0.16/M =", g._price_nudge(0.16))
print("price nudge @0.002/M =", g._price_nudge(0.002))
print("price nudge neutral =", g._price_nudge(None))
