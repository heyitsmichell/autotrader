"use client";

import { usePoll } from "@/lib/usePoll";
import type { Api } from "@/lib/api";
import { num, pct } from "@/lib/format";
import type { ScorecardPayload, ScorecardStrategy } from "@/lib/types";
import Empty from "@/components/ui/Empty";
import Mark from "@/components/ui/Mark";
import Section from "@/components/ui/Section";
import { sleeveColor } from "@/components/strategies/sleeveColors";
import css from "@/components/strategies/Strategies.module.css";

const VERDICTS: Record<ScorecardStrategy["verdict"], { label: string; tone: "gain" | "loss" | "warn" | "neutral" }> = {
  yes: { label: "Working", tone: "gain" },
  no: { label: "Not working", tone: "loss" },
  below: { label: "Below expectations", tone: "warn" },
  unclear: { label: "No clear edge", tone: "neutral" },
  early: { label: "Too early", tone: "neutral" },
  none: { label: "Not funded", tone: "neutral" },
};

const part = (v: number | null | undefined, digits = 1) => (v == null ? "—" : pct(v * 100, { digits }));
const points = (v: number | null | undefined) => (v == null ? "—" : pct(v, { digits: 2 }));
const tone = (v: number | null | undefined) => (v == null || v === 0 ? "" : v > 0 ? css["gain"] : css["loss"]);

export default function Scorecard({ api }: { api: Api }) {
  const { data, error } = usePoll<ScorecardPayload>(api, "/api/scorecard", 300_000);
  if (!data) return <Section title="Is it working?">
    <p className={css["muted"]}>{error ? "Could not load the scorecard." : "Loading…"}</p></Section>;

  const m = data.missed;
  return <>
    <Section title="Is it working?" meta="Each strategy against simply holding SPY over the same days">
      <div className={css["scroll"]}>
        <table className={css["dtbl"]}>
          <thead><tr><th scope="col">Strategy</th><th scope="col">Verdict</th><th scope="col">Trading days</th>
            <th scope="col">Return</th><th scope="col">SPY</th><th scope="col">Difference</th>
            <th scope="col" title="Where 90% of simulated runs of the backtest were after this many days">Expected range</th></tr></thead>
          <tbody>{data.strategies.map(s => {
            const diff = s.ret == null || s.spy_ret == null ? null : s.ret - s.spy_ret;
            const v = VERDICTS[s.verdict];
            return <tr key={s.id}>
              <td><i className={css["chip"]} style={{ background: sleeveColor(s.id, s.color_slot) }}/>{s.name}</td>
              <td><Mark tone={v.tone} title={s.text}>{v.label}</Mark></td>
              <td>{s.days} of {s.min_days}</td>
              <td>{part(s.ret)}</td><td>{part(s.spy_ret)}</td>
              <td><span className={tone(diff)}>{part(diff)}</span></td>
              <td>{s.low == null || s.ret == null ? "—" : `${part(s.low)} to ${part(s.high)}`}</td>
            </tr>;
          })}</tbody>
        </table>
      </div>
      {data.strategies.filter(s => s.verdict !== "early" && s.verdict !== "none").map(s => <p key={s.id} className={css["rule"]}><b>{s.name}:</b> {s.text}</p>)}
      <p className={css["rule"]}>A verdict needs {data.strategies[0]?.min_days ?? 126} trading days, about six months.
        Falling below the expected range is flagged sooner.</p>
    </Section>

    <Section title="Could the backtest be luck?" meta={`${num(data.trials, 0)} ideas have been tested`}>
      <p className={css["rule"]}>Test enough ideas and some look good by chance. This is the probability that each
        backtest shows a real edge after allowing for that. {pct(data.luck_needed * 100, { sign: false, digits: 0 })} is
        the usual bar.</p>
      <div className={css["scroll"]}>
        <table className={css["dtbl"]}>
          <thead><tr><th scope="col">Strategy</th><th scope="col">Probability it is real</th><th scope="col">Result</th></tr></thead>
          <tbody>{data.strategies.map(s => <tr key={s.id}><td>{s.name}</td>
            <td>{s.luck == null ? "—" : pct(s.luck * 100, { sign: false, digits: 0 })}</td>
            <td>{s.luck_pass == null ? "—" : s.luck_pass ? "Passes" : "Not proven"}</td></tr>)}</tbody>
        </table>
      </div>
    </Section>

    <Section title="Missed trades" meta={`Swing stock ideas, last ${m.days} days, each counted once a day`}>
      {m.n === 0 ? <Empty>No buy ideas were blocked or left unfilled.</Empty> : <>
        <p className={css["rule"]}>{num(m.bought, 0)} ideas were bought and {num(m.n, 0)} were not. The missed ones moved{" "}
          {points(m.avg_ret_5d)} on average over the next 5 trading days, {points(m.avg_vs_spy_5d)} compared with SPY
          ({num(m.scored, 0)} old enough to score). If they trailed SPY, skipping them helped.</p>
        <div className={css["scroll"]}>
          <table className={css["dtbl"]}>
            <thead><tr><th scope="col">Why it was missed</th><th scope="col">Ideas</th><th scope="col">Scored</th>
              <th scope="col">5-day move</th><th scope="col">Compared with SPY</th></tr></thead>
            <tbody>{m.reasons.map(r => <tr key={r.reason}><td>{r.reason}</td><td>{num(r.n, 0)}</td><td>{num(r.scored, 0)}</td>
              <td>{points(r.avg_ret_5d)}</td><td>{points(r.avg_vs_spy_5d)}</td></tr>)}</tbody>
          </table>
        </div>
      </>}
    </Section>
  </>;
}
