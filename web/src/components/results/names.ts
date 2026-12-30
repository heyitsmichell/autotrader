import { sleeveColor } from "@/components/strategies/sleeveColors";
import { shadowColor } from "@/components/strategies/shadowColors";

/** Display names for every strategy id the Results tab shows (live sleeves, then shadows). */
export const STRATEGY_NAMES: Record<string, string> = {
  swing: "Swing", momentum: "Momentum", putwrite: "Put-write", vaa: "VAA",
  mom_skip1w: "Momentum, skip 1 week", overnight_mom: "Overnight momentum", vaa_g4: "VAA-G4",
  swing_dynamic: "Swing, dynamic top-100", amihud_quality: "Amihud illiquidity + quality",
  crypto_trend: "Crypto trend (IBIT/ETHA)", ibit_put_trend: "IBIT put-write, trend gated",
  ibit_put_always: "IBIT put-write, always on", spy_hold: "S&P 500 fund (SPY)", steady_mix: "Steady mix",
};
export const LIVE_IDS = ["swing", "momentum", "putwrite", "vaa"];

export const strategyName = (id: string): string => STRATEGY_NAMES[id] ?? id;
export const strategyColor = (id: string, live: boolean, index = 0): string =>
  live ? sleeveColor(id) : shadowColor(id, index);
